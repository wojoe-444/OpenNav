# National road tiles and cross-boundary routing under 1 GB

Design for #56 (P0), part of #52 (100,000 Lower-48 trips in <= 3,600 s on 2 vCPUs, <= 1,000,000,000
bytes for everything including workers and charged file cache, swap off, offline).

Status: **design only.** No code, data, branches or tracker state were changed. Everything marked
*measured* was measured on the local Atlanta build (1,010,903 directed edges, 435,503 nodes) with the
code at `63da8ae` plus the uncommitted working-tree edits. Everything marked *estimate* is arithmetic
from those measurements or from public figures and must be replaced by a measured number at the gate
named next to it. Nothing here claims national coverage or national speed.

Contents: 1 Ground truth - 2 Scope and non-goals - 3 Preserving vehicle restrictions before car
filtering - 4 Tile model - 5 Versioning - 6 Offline package - 7 Routing and shortcuts - 8 Memory
accounting and budget - 9 Workers and I/O - 10 Two-tile fixture - 11 Cross-tile parity tests -
12 Go/no-go - 13 Work plan - 14 Risks and open questions.

---

## 1. Ground truth from the current code

### 1.1 Measured cost of the monolithic engine (Atlanta, 1.01 M edges)

| Stage | RSS (MB) | Notes |
|---|---:|---|
| interpreter + numpy + pyarrow imports | 91 | `graph.py` imports pyarrow at module top |
| after `RoadGraph.load` | 267 | numpy arrays 144 MB; the rest is Python objects (`signs` 3,446, `banned` 4,209, 307,423 `seg_ids` strings, 34,593 names) and unpickle slack |
| after `CostModel` | 290 | `free_time`, `speed_mps` 16 B/edge; `features()` allocates a transient 17-column float64 matrix (136 B/edge) |
| after `Router` | 638 | turn arcs 1,838,541 (`t_in`,`t_out` int64 + `turn_route` float64 = 14.5 B/edge each); snap index `_snap_pts` 75 B/edge + `_snap_owner` 38 B/edge + cKDTree ~114 MB (4.76 M densified points) |
| after first `_weights()` | 685 | `edge_time` + `arc_w` (float64) |

So the present engine costs about **590 B per directed edge resident** (685 MB / 1.01 M, minus the 91 MB
baseline), and Atlanta alone is 69 % of the 1 GB budget. A per-edge array breakdown of the graph
itself (bytes/edge): geometry 67.4 (4.26 M float64 pairs), lengths/speeds/bearings 8 each, ids and
flags 4-8 each. At 590 B/edge, a Lower-48 graph would need tens of GB; the design therefore cannot
"shrink the monolith", it must page.

*Estimate, replace at G0:* the Lower-48 drivable graph is on the order of 10^8 directed edges
(Atlanta's bbox is ~3,000 km^2 and dense; US public road length is several million km, pieces split at
every connector, two directions for most). Even at an aggressive 45 B/edge that is ~4-6 GB, so
**nothing national can be resident**; only a bounded working set of tiles plus a small skeleton.

### 1.2 Code facts the design must respect (file:line)

- `graph.py:84-112` `car_access` evaluates Overture `access_restrictions` per piece at its midpoint
  and direction, and `graph.py:311-313` **drops the directed edge** when it returns not-allowed. Edges
  a car may not use never reach the graph, so no other profile can ever recover them. This is the
  "car filtering before preservation" problem.
- Rules `car_access` ignores *by design*: rules naming only non-car modes (`_car_mode` False, line
  92), and every rule with `when.vehicle` (line 94, "assume a passenger car passes"). `when.during`
  on a deny sets `F_TIMED` and leaves the edge allowed (line 98). Rule order matters: later rules can
  overwrite `allowed` set by earlier ones (denied sets False, a later mode-allowed sets True). Any
  re-implementation must evaluate rules in stored order.
- `graph.py:353-372` turn restrictions: only single-hop sequences (`len(seq) != 1` skipped), `during`
  skipped, mode filter via `_car_mode`, but **`when.vehicle` is not checked**, so a truck-only turn
  ban is applied to cars today. `final_heading` and `heading` filter edges. There are **no tests**
  for prohibited transitions (`grep` over `tests/` finds none), so current behaviour is unpinned.
- Edge/arc identity is positional: `seg_idx` is the parquet row order, `piece_idx` the piece number,
  `E[...]` lists are in build order. Two builds from a differently ordered parquet give different
  arrays. `ensure_region` (`engine/__init__.py:28`) invalidates a cached graph by comparing
  `graph.pkl` mtime to `graph.py` mtime, not by a version.
- `search.py:116-139` `_build_turns`: arcs are `(e_in, e_out)` for every out-edge at `dst[e_in]`;
  u-turns onto the same `(seg_idx, piece_idx)` are dropped unless the node is a dead end
  (`k <= 1`, where `k` is the out-degree **in the car graph**); banned pairs dropped.
- `profile.py:254-279` turn components need, for `e_in` and `e_out`: `bearing_end[e_in]`,
  `bearing_start[e_out]`, `cls`, `F_LINK`, `length_m[e_in] > 15`, and the node context
  `node_roads[v]`, `node_arterials[v]`. `_node_context` (`profile.py:154`) counts distinct road
  identities (`name_idx`, else `ref_idx`, else `seg_idx`) over **car edges incident to the node**.
  Across a tile boundary an incident edge lives in another tile and its `name_idx`/`seg_idx` are
  tile-local, so this cannot be recomputed at load time per tile.
- `profile.py:288` `turn_costs(routing=True)` adds `restricted_penalty_s` when entering a
  `F_RESTRICTED` edge from a non-restricted one. This is a **search-only** cost; reporting uses
  `routing=False` (`search.py:386-393`). Routing cost and real time are different weights.
- Traffic (`profile.py:180-240`): `urban()` normalises road density by the **global maximum cell**
  of the loaded graph and defines `core` as the densest cell; `lat0 = median(node_lat)`. On a
  national graph that is one core and one normaliser for the whole country, which is wrong, and it
  changes Atlanta's numbers if Atlanta is built inside a bigger graph. Edge time factor is
  `1 + cw[cls]*urban*(level(t) + dir_weight*radial(t)*falloff)` clipped to [0.8, 4]; `level` and
  `radial` are scalars per `(weekday, minute)` (`search.py:_weights` caches on exactly that key).
- Search (`search.py:256-346`) is line-graph Dijkstra via `scipy.sparse.csgraph.dijkstra` on a CSR
  built per query with `N = n_edges + 2 + k` states, with the "start copy" trick for origin edges.
  That is O(whole graph) per query: it cannot be the national query kernel.
- Snapping (`search.py:162-207`): 64 nearest densified points, unique candidate edges, highway/link
  excluded unless `allow_highway`, best distance with a 0.05 m hysteresis whose result depends on
  iteration order (`np.unique` sorted by build-order edge index), returns all edges of the winning
  `(seg, piece)` with a fraction each.
- Guidance, names, signs, `seg_ids` strings and full-resolution geometry are needed by the viewer and
  `opennav route`, **not** by a batch of "road distance and modeled ETA". They are a sidecar in the
  tile design, never loaded in batch mode.
- The working tree has uncommitted edits in `search.py` (adds `path_parts`/`join_parts`),
  `guidance.py`, `opennav_local.py`, `tests/test_engine.py`. This design depends only on the
  committed semantics of `search`/`snap`/`turn_costs`.

---

## 2. Scope and non-goals

In scope: a read-only, offline, tile-paged routing backend for **single best route** distance and
modeled ETA between coordinate pairs, for profile `car` (shipped), with the data model able to carry
other motor profiles without a rebuild from raw Overture.

Out of scope for this design: alternatives, guidance/steps at national scale, live traffic, pedestrian
and bicycle networks, multi-hop turn restrictions (kept as an explicit coverage gap, section 14),
changes to the existing viewer or `Engine.load(region)` path.

**Compatibility rule.** `RoadGraph`, `graph.pkl`, `Router`, `Engine`, `opennav serve` and
`opennav route/score/calibrate` keep working unchanged. The national backend is a new package
(`opennav/tiles/`) plus a batch CLI entry. Shared logic (access rules, turn model, cost model) is
extracted once and called from both paths; the monolithic path is the **oracle** for every parity
test below, so it must not be edited to resemble the tile path.

---

## 3. Preserving vehicle restrictions before car filtering

### 3.1 Principle

Compile Overture rules into a profile-neutral, interned rule table at build time; evaluate a
**versioned profile** against it to produce per-edge `allow` bits and flags; keep an edge in the
tile when **any supported profile** may traverse it; keep the raw rule residue for rules that depend
on run-time context (vehicle dimensions, departure time). Car filtering becomes a *view*, not a
deletion.

### 3.2 Stages

1. **Extract** (existing `overture.fetch_segments`): unchanged columns. Add no columns; the raw
   `access_restrictions`, `prohibited_transitions`, `speed_limits` are already fetched.
2. **Rule compile** (`engine/access.py`, new, shared with `graph.py`): per segment, for each rule
   keep, verbatim and in original order:
   `(access_type, between, when.heading, when.mode[], when.using[], when.recognized[], when.during,
   when.vehicle[])`. Intern into a per-build rule dictionary: `rule_id -> fixed record`
   (`kind u8, mode_mask u32, heading u8, between_lo/hi f32 or none, using_mask u16,
   recognized_mask u16, during_id u32, vehicle_pred_off u32/len u8`). `during` strings are interned
   and **not evaluated** (today they only raise `F_TIMED`). Vehicle predicates are normalised to SI
   `(dimension, comparison, value)` (height/width/length m, weight kg, axle_count). Unknown mode
   strings go to an overflow table with a stable 32-bit hash so a new Overture value never silently
   becomes "no mode".
3. **Per-piece applicability** (build time, static): for each piece and direction, keep only rules
   whose `between` covers the piece midpoint and whose `heading` matches, preserving order. This is
   exactly the `_applies`/`_heading_ok` prefilter in `car_access`, so no information is lost that any
   profile could use.
4. **Profile evaluation**: a profile is a hashed, versioned record
   `{id, version, classes, car_like_modes, restricting_using, restricting_recognized,
   vehicle_policy: ignore | evaluate(dims), timed_policy: flag | deny_at(t), motor_only}`.
   `evaluate(profile, rules, direction) -> (allowed, flags)` is the single function.
   `car@1` is defined to equal today's `car_access` **bit for bit**, including rule-order
   semantics and "ignore `vehicle`". A second profile used only to prove preservation, `hgv@1`
   (`mode` set includes `hgv/truck`, `vehicle_policy: evaluate(height 4.0 m, weight 20,000 kg)`),
   ships in the fixture and in the national build's union set (3.4).
5. **Union retention**: an edge is written to the tile if it is allowed in *any* profile of the build's
   profile set. Edges are laid out **car-active first** (3.4) so the car runtime never touches the
   rest.
6. **Residue**: an edge keeps a rule list only if some rule on it depends on run-time context (a
   `vehicle` predicate, a `during`, or a mode-specific rule that a non-built profile might need).
   Everything else carries only per-profile 2-bit state (`allowed`, `restricted`/`timed`
   flags are already in `flags`). *Estimate:* residue edges are a few percent; measure at G1.

### 3.3 Turn restrictions get the same treatment

`prohibited_transitions` are compiled into a table
`ban(from_edge_key, to_edge_key, mode_mask, vehicle_pred_ref, during_id, heading filters)` instead of
being filtered to car at build. For `car@1` the evaluator reproduces today's rule: single-hop only,
`during` skipped, non-car-mode skipped, **`vehicle` currently ignored (bans apply)**. That quirk is
kept for `car@1` *and recorded in the manifest as a known behaviour* (section 14, R7); a future
`car@2` may stop applying vehicle-conditional bans to cars, as a versioned, measured change, never as
a side effect of tiling. Bans are stored by `edge_key` pairs so they survive tile boundaries
(section 4.4).

### 3.4 Memory-neutral for the car runtime

Per tile, edges are sorted into group A (active in `car@1`) then group B (active only in other
profiles), each group in `edge_key` order. Every column is stored as `[A-prefix | B-suffix]`
contiguously. A car-profile load maps only `[0, nA)` of each column, so non-car edges cost disk but
**zero resident bytes and zero page-cache charge** (the files are opened with `MADV_RANDOM`; the
suffix is never faulted). Per-profile `allow` is therefore `edge_local < nA_profile` for car and a
bitmap for other profiles. Gate G1 requires measured car resident memory to be unchanged (+0 B/edge
within noise) versus a car-only build, and file size overhead <= 3 %.

### 3.5 Profile-dependent derived data (do not share across profiles)

Anything derived from "the edges this profile can use" is per-profile and stored with the profile key:
out-degree and the dead-end rule for u-turns, `node_roads` / `node_arterials`, turn arcs and their
`ban` filtering, and every overlay entry (section 7). The car and hgv node contexts differ wherever a
car-denied road meets a node. Storing them as per-profile node columns (2 x u8 per node) computed at
build time over **global** knowledge replaces the load-time `_node_context`.

### 3.6 Pinning current behaviour

Before any code moves, add golden tests (also deliverable of #56's implementation PR 1):
`car_access` outputs for a synthetic corpus covering every branch above, rule-order inversions, the
`vehicle` ignore, `during` on deny, `designated`, mixed mode lists; a frozen
`(allowed, flags)` hash over the full Atlanta edge set; a frozen set of `banned` pairs as
`(seg_id, piece, dir)` keys; and tests for `prohibited_transitions` (none exist today).

---

## 4. Tile model

### 4.1 Stable identifiers

| Id | Definition | Stable across |
|---|---|---|
| `node_key` | 64-bit hash of the Overture `connector_id` (UUID); builds assert uniqueness and fall back to 128-bit only if a collision is ever found | releases, as long as GERS ids persist |
| `edge_key` | 64-bit hash of `(segment_id, connector_a, connector_b, direction, k)` where `k` is the occurrence ordinal of an identical `(segment, a, b)` triple (looped segments) | releases, same caveat |
| `tile_id` | index of the tile in the Morton-ordered tile directory | one data version only |
| `edge_ref` (runtime) | `u64 = tile_id << 32 | local_index` | one data version only |
| `piece_key` | `H(segment_id, connector_a, connector_b, k)`; both directions of a piece share it | releases |

Local indices are derived deterministically from `edge_key` order (3.4), so a rebuild from the same
release in any parquet row order yields byte-identical tiles (G2). Public outputs, test fixtures and
parity comparisons use **keys**, never local indices. `seg_idx`/`piece_idx` disappear from the tile
format; the "same piece" u-turn test becomes `rev_edge[e]` (precomputed local/global ref of the
opposite direction, or -1), which also frees 6 B/edge.

### 4.2 Partition

Tiles are contiguous ranges of the 32-bit Morton (Z-order) code of node coordinates, cut so that each
tile holds ~`T` directed edges (starting value 15,000, tuned at G7; smaller tiles cost portals but cut
I/O, section 9). A node's owner is the tile whose Morton range contains it, so there are **no
ties**: a node exactly on a cut belongs to exactly one tile. The tile directory is a sorted array of
Morton boundaries (a few thousand `u32`); lookup is a binary search. Partitioning uses node counts
from the manifest census, never geometry, so the same release always yields the same tiles.

### 4.3 Ownership

- **Node** -> tile containing it.
- **Directed edge** -> tile of its **tail** node. It stores length, class, flags, time inputs,
  bearings, `dst` as a `node_key`/local pair, `rev_edge`.
- **Turn arc** `(e_in -> e_out)` at node `v` -> tile of `v` (the head of `e_in`, the tail of
  `e_out`). So `e_out` and its cost are always local to the arc's tile.
- **Ghost-in records**: if `tail(e_in)` is in another tile, tile(v) stores a ghost: `edge_key` plus
  exactly the fields turn costing reads (`cls`, flags, `length_m > 15`, `bearing_end`, restricted
  bit, `rev_edge` key) ~ 12 B each. Arc weight in tile(v) is `turn_cost(ghost, e_out) + time(e_out)`,
  which is computable entirely inside tile(v). Ghost count is proportional to the tile perimeter.
- **Foreign geometry**: an edge whose geometry crosses tile rectangles other than its owner's is
  listed in each crossed tile's snap index with the clipped polyline (section 4.5).
- **Node context** (`node_roads`, `node_arterials`) is a build-time per-profile column, computed on
  the global data, so a boundary node has identical context in both tiles.

### 4.4 Turn restrictions across a boundary

A ban `(e_in, e_out)` is stored in the tile that owns the arc, i.e. tile(v), as
`(ghost_or_local_in, local_out)`. Because the *connector* is the shared node, both edges are always
incident to a node owned by exactly one tile, so each ban is stored exactly once and applied
exactly once; no ban is lost because its two segments sit in different tiles. The build verifies
`count(bans in tiles) == count(bans in monolithic build)` for the same profile (G2).
Signs (`signs[(fe,te)]`) follow the same ownership but live in the guidance sidecar.

### 4.5 Boundary snapping

Goal: identical result to the monolithic `Router.snap`. Procedure:

1. Locate the home tile of the query point. Candidate set = edges owned by the home tile **plus
   foreign edges** listed in its snap index.
2. Evaluate nearest-edge distance `d` with the same projection constants (`_k` from a fixed
   per-tile-set latitude, section 14 R5) and the same highway/link exclusion.
3. Visit every other tile whose rectangle is within `d + 0.05 m` of the point and merge candidates,
   then apply the monolithic selection rule (nearest by distance, then 0.05 m hysteresis, ties
   broken by `edge_key` order, which replaces the build-order tie break; exact ties are counted in
   G4 and excluded from the equality assertion but must be listed).
4. Return all edges of the winning `piece_key` (the two directions) with fractions, as today.

The per-tile snap index is a coarse uniform grid (cell ~ 100 m) of edge ids, **not** a KD-tree over
densified points (that structure is ~113 B/edge today). It is paged in only for tiles touched by a
snap, and only the cells near the point are read from the geometry column. A point farther than
`R_max` (default 2 km, configurable) from any admissible edge is a reported exclusion (never a
route).

---

## 5. Versioning

A package is identified by `data_version = <overture release>+<schema N>+<build hash>` and carries:

- `schema_version` (tile binary layout), `profile_set` (id, version, content hash of each profile),
  `rule_table_hash`, `turn_model_version` (hash of the turn-component definitions and thresholds
  in `profile.py`), `cost_schema_version` (which `Params` fields feed stored columns), and
  `tile_hash[tile_id]` (SHA-256 of each tile file) listed in the manifest.
- Stored cost columns are **parameter-independent inputs** (`t_limit`, group, length), not
  parameter-dependent times, so `opennav calibrate` and `with_params` keep working without a data
  rebuild. Parameter-dependent products (edge times, arc weights, overlay metrics) are keyed by
  `params_key(params)` (the existing value-based key in `engine/__init__.py:37`) and the time key
  (section 7.3).
- **Invalidation graph** (explicit, replacing the mtime check in `ensure_region`):
  Overture release -> everything. Profile or rule-table change -> that profile's allow bits, node
  contexts, arcs, overlays. Turn-model change -> arc weights, overlays. `Params` change ->
  edge times, arc weights, overlays (no tile rewrite). One tile's hash change -> that tile, its
  ghost neighbours, and the overlay cells that span it.
- A loader refuses to open a package whose manifest hash chain does not verify, and refuses
  mixing a profile/overlay with a mismatching `data_version`. Every output row records
  `data_version`, `profile`, `params_key`, `time_key`.
- `opennav tiles diff A B` reports added/removed/changed `edge_key`s between releases (keys are
  stable); used to review a release bump before adopting it.

---

## 6. Offline packaging

```
national-<release>-s<N>/
  manifest.json            versions, hashes, tile directory (Morton boundaries), counts, build host
  tiles/NNNN.otile         one per tile: header, columns [A|B], ghosts, arcs per profile, snap grid
  rules/rules.bin          interned rule dictionary, vehicle predicates, during strings
  profiles/<id>@<v>.json   profile definitions (hashed)
  overlay/<profile>/<metric>/  per-tile boundary tables + skeleton levels (section 7)
  guidance/NNNN.names      names, refs, signs, full geometry (viewer / route only; not loaded in batch)
```

Rules: raw little-endian columns, 4 KiB-aligned, `np.memmap`-able, no pickle and no pyarrow in the
batch runtime (saves ~40 MB of import RSS, verify at G6; done in review WP2.1: no pyarrow or scipy in the
native tile worker, measured -39 MB private commit per worker on Windows, docs/measurement.md). Files are immutable; the manifest is the
only mutable file and is written last. Installing is copying a directory and running
`opennav tiles verify` (hash check, offline). Compression is used only for the guidance sidecar and
the archive form of the package, never for files the runtime maps.

Per-edge disk, car-active (*estimate*): core 45 B + compacted geometry ~34 B (int32 deltas, 4.2
points/edge) + snap grid ~8 B + guidance sidecar ~20 B ~= 105 B/edge, i.e. ~10 GB per 10^8 edges
before overlays. Overlay size is the dominant unknown (section 7.4). Disk use is *reported*, not
limited, by #52; the build report records the exact bytes per component and the build host.

---

## 7. Routing and shortcuts

### 7.1 Search state and exact semantics

The national router keeps the monolithic semantics unchanged: state = directed edge, arc weight =
`routing turn cost + time(e_out)`, start-copy trick for origin edges, target arc weight
`offset - (1 - frac_t) * t[e]`, `max(w, 1e-6)`, u-turn drop with the dead-end exception evaluated on
the **profile's** out-degree, `restricted_penalty_s` as routing-only cost. Output per trip: edge path,
then `path_times` (real seconds, `routing=False` turns, clipped first/last fractions via
`traversed_fractions`) and distance from `length_m * fraction`. Distance and ETA are computed from
the **unpacked path** with the same formulas as `opennav_local.route_points`, never from a shortcut's
stored sum, so shortcut error cannot leak into reported numbers.

### 7.2 Hierarchy: exact customizable overlay (recommended)

A two-level CRP-style scheme over the turn-expanded graph:

- **Level 0**: tiles as above.
- **Level 1 (boundary overlay)**: per tile and profile, the portal set `P` = directed edges that
  enter the tile through a ghost (entry portals) and directed edges that leave it (exit portals).
  The table `W[in_portal, out_portal]` holds the shortest routing cost inside the tile (turn-aware,
  includes the in-tile turn costs), plus the corresponding real seconds and meters, plus a
  "no path" sentinel. Entries are shortcuts in the sense of 7.5.
- **Level 2 (skeleton)**: groups of adjacent tiles ("cells") with the same construction over level-1
  portals, giving a bounded-size graph for long trips. Cell size is a tuned parameter. A third level
  is allowed if G7 requires it.
- **Query**: snap origin and destination; Dijkstra inside the origin tile and (backward) inside the
  destination tile to their portals (full tile loads); bidirectional search over the overlay using
  only level-1 tables of tiles near the endpoints and level-2 elsewhere; unpack the path by
  recursive local searches in the tiles it crosses (tiles loaded transiently, then evicted).

Why this scheme: it is exact (tests can demand identical paths, section 11), it does not require a
metric-independent hierarchy ordering, it handles turn costs and bans because portals are *edges*,
and customization (recomputing `W`) is local to tiles. Alternatives considered:

| Option | Why not (now) |
|---|---|
| Edge-based contraction hierarchies | Shortcuts bake in one metric; Atlanta's traffic factor depends on `(weekday, minute)` and is clipped, so a shortcut set is valid for exactly one time key; unpacking and turn costs make edge-based CH heavy; kept as the **fallback** (section 12 ladder F3) |
| Highway-class skeleton (long trips on motorway/trunk only) | Not exact; fails "prove correctness first". Allowed only as a disclosed approximation with measured error |
| Live whole-graph Dijkstra per query | O(10^8) per query; ruled out by the arithmetic: 7,200 CPU-s / 100,000 trips = **72 ms per trip** (all stages) |

### 7.3 Time handling

The batch accepts one departure per run (default: resolved once at start, like
`route_points` resolves `departure` once). The traffic model reads `(weekday-class, minute)` only
through `peak()`; weekend is one class, so there are at most 2 x 1440 distinct keys. Overlay
metrics are built per **time key set** `K` chosen at package build (e.g. weekday AM peak, midday, PM
peak, night; weekend midday, night; plus free flow). A run requests a key; the loader maps it to the
nearest stored key **only if** the measured ETA deviation for that quantisation passed G7b, otherwise
the run fails with "time key not in package" and the operator rebuilds. Overlay disk grows linearly
with `|K|`; this is the main disk multiplier (7.4). Customizing on the fly per run is rejected:
*estimate* ~hours at national scale (portals x tile Dijkstra), not offline-compatible with the time
budget.

### 7.4 Overlay size and customization cost (estimates to verify)

Per tile with `T = 15,000` edges, perimeter portals scale ~ sqrt(T) x branching, order 300-600 in
each direction; `W` is `|P_in| x |P_out|` x (cost f32 + seconds f32 + meters u32 = 12 B) ~ 1-4 MB per
tile per metric. With ~7,000 tiles that is ~7-28 GB per metric per profile before level 2, times `|K|`.
Build cost: one in-tile Dijkstra per entry portal, i.e. a few hundred x (15,000-edge Dijkstra). These
numbers are *estimates*; G7 measures them on Atlanta (as 64 tiles) and on a multi-state subset
before any national build, and the go/no-go compares measured overlay bytes and build hours against
what the budget allows.

### 7.5 Profile-specific shortcut validity (hard rule)

A shortcut is any stored composite: an overlay `W[i,j]` entry, a level-2 arc, or a CH arc if the
fallback is used. It is valid **only** under its full validity key:

```
validity_key = H( profile_id@version, profile_content_hash, rule_table_hash,
                  turn_model_version, params_key, time_key,
                  tile_hash of every tile the shortcut spans, schema_version )
```

- The key is stored in each overlay file header and in the manifest; the loader **fails closed** on
  any mismatch (never "best effort"). Overlay files are named by `profile/metric` and never shared
  between profiles even when numerically identical, because unpacking may traverse an edge the other
  profile forbids.
- A shortcut stores three weights: routing cost, real seconds, meters. Route choice uses cost;
  reported ETA/distance come from the unpacked path (7.1).
- A shortcut never spans a tile whose `tile_hash` it was not built against; changing one tile marks
  the overlay cells containing it stale and the build recomputes only those.
- Unpacking asserts that every edge it emits is `allowed(profile)`; a violation is a build/runtime
  bug and aborts the run (counted in G5, expected zero).
- Per-profile node context, out-degree and bans are inputs to `W`, so they are covered by
  `profile_content_hash` + `tile_hash`.

### 7.6 Query-time kernel

`scipy.csgraph.dijkstra` (current) builds a CSR over the entire state space per query and cannot be
the kernel. The tile router needs a small compiled kernel (priority queue over a bounded local state
set with dictionary-free arrays) or an extension. Whether scipy's Dijkstra releases the GIL (decides
threads vs processes, section 9) is **not verified here**; G7 spike answers it. New runtime
dependencies are a decision for #56's implementation PR, not assumed in this design; the pure
numpy/Python fallback exists for the parity tests only, never for performance claims.

---

## 8. Memory accounting and budget

### 8.1 What counts

The acceptance limit is **1,000,000,000 bytes (decimal)** for the *entire* run: interpreter(s),
parent and workers, numpy/mmap data, I/O buffers, and charged page cache, with swap disabled. Python
object sizes, `sys.getsizeof` and `tracemalloc` do not see numpy/mmap/page-cache, and RSS
double-counts shared pages. Therefore the qualifying number is the **cgroup v2** figure
(`memory.current`, `memory.peak`, with `memory.stat`'s `anon`, `file`, `file_mapped`, `shmem`,
`slab`, `sock`) of the run's cgroup, which includes all child processes and charged file cache.

### 8.2 Three independent meters, cross-checked

1. **`CgroupMeter`** (qualifying): samples `memory.current` at >= 10 Hz and reads `memory.peak` at
   exit; records the `anon/file/shmem` split and `memory.events` (`high`, `max`, `oom`, `oom_kill`)
   and `pgmajfault`. The run is launched with `MemoryMax=1000000000`, `MemorySwapMax=0`
   (`systemd-run --scope` or `docker --memory=1000000000 --memory-swap=1000000000`), and the report
   records the swap setting read back from the cgroup. Pass requires `oom_kill == 0` **and** the run
   completed all trips.
2. **`Ledger`** (in-process): every tile load, scratch array, output buffer and shared mapping is
   registered with `(owner, bytes)`; the tile cache evicts on `ledger.resident > cap`. It is the
   control loop that keeps us under the limit.
3. **`SmapsMeter`** (diagnostic): sums `Pss` from `/proc/<pid>/smaps_rollup` over parent and
   workers. Not qualifying (excludes page cache).

Consistency rule: `|ledger - (cgroup anon + file_mapped)| <= 15 %` after warm-up, else the run is
flagged **accounting-unreliable** and cannot be used as evidence. Windows runs (the dev host)
exercise functionality only and are labelled non-qualifying.

### 8.3 File cache is a budget line, not noise

Mapped tile pages count. The cache design therefore never relies on the kernel's page cache to
bound memory: tiles are read with `pread` into ledger-owned buffers (or mapped with `MADV_RANDOM`
and released with `MADV_DONTNEED` on eviction) and `posix_fadvise(DONTNEED)` is issued on eviction
so unevicted clean pages do not accumulate in the cgroup. The explicit allowance for readahead and
unflushed cache is 100 MB (below).

### 8.4 Proposed allocation (design targets, 1,000,000,000 B total)

| Line | Bytes | Basis |
|---|---:|---|
| Interpreter + numpy/scipy + our modules, parent | 150 M | measured 91 MB with pyarrow+numpy; scipy and our kernel add; pyarrow removed from batch path. Workers are forked, so shared pages are charged once (verify, `gc.freeze()` before fork) |
| Shared read-only skeleton (tile directory, level-2 overlay for the active time key, rule table, profile tables, node-key hash index) | <= 250 M | mmap `MAP_SHARED`, one charge for all workers |
| Per-worker tile LRU | 2 x 150 M | ~45 B/edge x 15,000 edges ~ 0.7 MB per tile plus arc/ghost/time arrays ~ 1 MB: ~150 tiles per worker. *Estimate*; the table is `tile_bytes = Sum(columns) + arcs + ghosts + time arrays` and is asserted at G6 |
| Per-worker search scratch (heap, labels for touched states, unpack buffers) | 2 x 40 M | bounded by a hard cap on touched states per query; exceeding it fails the trip with a counted error, not a bigger heap |
| Input/output streaming (chunks of ~10,000 trips) | 20 M | rows are streamed, never loaded whole |
| Page-cache/readahead allowance (fadvise-bounded) | 100 M | 8.3 |
| **Subtotal** | **900 M** | |
| Headroom | 100 M | >= 10 % so that kernel structures and allocator fragmentation do not breach |

Per-edge resident target for a paged-in tile (car, *estimate*, vs 590 B/edge today): `dst` 4 +
`length` 4 + `cls/flags` 2 + `t_limit` 4 + `group` 1 + `free_time` 4 + `edge_time` 4 + bearings 2x2 +
traffic columns (`urban`, `inbound`, `falloff`) 6 + arc weights ~7.4 + CSR offsets ~1.7 + node
context ~1 + `rev_edge` 4 ~= **48 B/edge**. Geometry, names, signs, snap grid are not resident
except for touched pages.

### 8.5 Tile cache policy

LRU by bytes, per worker, with **pinning** for tiles in use by the current query and for the
destination/origin tiles of the current trip; eviction cannot fail a trip. Hit/miss, bytes read and
eviction counts are reported per run. Deterministic output must not depend on cache contents (G9).

---

## 9. Worker sharing and I/O

### 9.1 Processes vs threads

Two workers on 2 vCPUs, **forked from a parent that has already mapped the shared skeleton**; the
parent does coordination and I/O only (it idles). Big data lives in mmap'd numpy arrays, never in
Python object graphs, so copy-on-write does not duplicate it through refcount writes. If G7's
spike shows the kernel releases the GIL, threads in one process replace workers (removes the second
interpreter, ~50-100 MB); the allocation above is the conservative process case.

### 9.2 Work partition

Trips are sorted by the Morton code of the **origin tile**, cut into chunks of ~500 trips, and chunks
are handed out dynamically (work stealing at chunk granularity) so both workers stay busy and each
worker's origin tiles are mostly disjoint, which keeps the two LRUs from holding the same hot tiles.
Chunk and trip ids are fixed before dispatch, and results are written back by trip index, so output
order and values do not depend on scheduling (G9).

### 9.3 Time budget (7,200 CPU-s across 2 vCPUs in 3,600 s)

| Stage | Budget |
|---|---:|
| process start + manifest verify (hash of directory, not tiles) + skeleton map | <= 30 s wall |
| input parse + validation (100,000 pairs) | <= 5 s |
| snapping (200,000 points; current `snap` is a Python loop per candidate edge) | <= 600 CPU-s (3 ms/pt, to be measured; vectorise if over) |
| routing + unpack + ETA/distance | <= 5,000 CPU-s (50 ms/trip) |
| output | <= 10 s |
| slack for cold I/O and GC | >= 1,400 CPU-s |

### 9.4 I/O estimate (to measure at G8)

Per trip the origin tile and destination tile are read in full (~0.7 MB car-active core + the snap
cells it touches); the origin side amortises because trips are origin-sorted; the destination side is
effectively random for scattered trips, so the worst case is
`100,000 x tile_bytes ~ 100,000 x 1 MB = 100 GB`, i.e. ~28 MB/s sustained over an hour on top of
overlay reads. With T = 15,000 that is within an NVMe's reach but **not** within a throttled
network disk, so the benchmark host's disk class is part of the report. Mitigations, in order:
smaller tiles (cut tile_bytes), a destination-tile read cache using leftover LRU, sorting by
`(origin tile, destination tile)` within chunks, a compact "destination view" (backward
portal-distances from the destination point only needs the arc+edge columns, not geometry/guidance).
G8 sets the measured ceiling.

---

## 10. Two-tile correctness fixture

A pure-Python, offline fixture built with the same `seg()`/`wkb()` helpers as
`tests/test_engine.py`, so it is Overture-shaped and exercises `build_graph` -> tile build -> router.
Coordinates in degrees, `S = 0.01`; the tile cut is the vertical line `lon = 1.5 S` (Morton cut
forced by test configuration: `tile_target_edges` tiny, plus a unit test that the Morton cut equals
the intended vertical line).

```
   WEST tile                      |   EAST tile
   A(0,S) ---- B(S,S) ------------+--- C(2S,S) ---- D(3S,S)
    |            |  \  (bulge K)  |      |              |
    |           J1 ---(gate)------+------J2             |
    |            |                |      |              |
   E(0,0) ---- F(S,0) ------------+--- G(2S,0) ---- H(3S,0)
```

Segments (connectors at the listed nodes; `J1`/`J2` are mid-segment connectors on `BF`/`CG`):

| Segment | Shape | Rules | What it tests |
|---|---|---|---|
| AB, EF, AE, BF | residential, west | - | ordinary in-tile |
| CD, GH, DH, CG | residential, east | - | ordinary in-tile |
| **BC** | crossing, residential | one-way east (deny `heading: backward`); deny `vehicle height > 3.0 m` | crossing edge (tail west, head east); `car@1` ignores the vehicle rule, `hgv@1` honours it |
| **FG** | crossing, primary, 45 mph, US-41 | - | fast crossing; restricted-entry/turn costs at the ghost |
| **GATE** J1->J2 | crossing, service | allow `using: at_destination` | `F_RESTRICTED` with ghost-in; routing-only penalty must apply identically across the cut |
| **K** B->F | tail and head both west, geometry bulges east to lon 1.8 S | - | foreign-edge snapping: a point at (1.7 S, 0.5 S) is in the east tile, its nearest edge is owned by west |
| **HGV** F->C diagonal | crossing | deny `mode:[car]`, allow `mode:[hgv]` designated | **car-denied, truck-allowed**: dropped by today's `build_graph`, must be present (group B) and absent from the car view |
| **TURN-1** | ban at B: AB -> BC | `prohibited_transitions` `no_left`-style, single hop | ban whose from-edge is in west and to-edge is the crossing |
| **TURN-2** | ban at G: FG -> GH | single hop | ban whose from-edge is the crossing (ghost-in in east) |
| **TURN-3** | ban at C: BC -> CD with `vehicle` condition | single hop with `when.vehicle` | pins today's quirk: bans with `vehicle` apply to `car@1` (documented, not endorsed) |
| a dead-end stub off H | residential | - | u-turn dead-end rule on the profile out-degree |

Required assertions (oracle = monolithic `Router` on the unsplit graph, same params, same time):

1. **Build**: tile edge/arc/ban multisets, as `edge_key`/`piece_key` pairs, equal the monolithic
   ones for `car@1`; the car view contains no HGV edge; the union view contains it exactly once per
   direction as allowed for `hgv@1`.
2. **Ownership**: every edge appears in exactly one tile as owner; every foreign-geometry edge is in
   the snap index of each tile it crosses; ghosts exist for exactly the cross-cut arcs
   (`BC`, `FG`, `GATE`, `HGV`, and `K` appears only as foreign geometry).
3. **Snap**: the K-bulge point returns edge K (owner west) from the east tile; points on and within
   1 m of the cut return the same edges as monolithic; a point > R_max from roads is an exclusion.
4. **Routes**, each for `car@1` and `hgv@1` (h = 4.0 m, 20 t), each direction, at free flow and at
   weekday 08:00: A->H, H->A, E->D, D->E, B->G, plus a same-edge and an in-tile pair. Cost equal to
   monolithic within 1e-3 s; edge key sequence identical wherever the second-best gap exceeds
   1e-3 s; ETA and distance equal within the section 11 tolerance.
5. **Restrictions**: `car@1` never uses HGV; `hgv@1` uses it on A->H (designed so it is strictly
   cheaper); `hgv@1` never uses BC; `car@1` honours TURN-1/2/3; H->A cannot use BC (one-way).
6. **Shortcut validity** with the overlay built for both tiles: car overlay queried as hgv fails
   closed with a key mismatch; an overlay built with a tampered tile hash is rejected; every
   unpacked path edge is allowed for the profile; hgv route through the overlay equals monolithic.
7. **Independence**: results equal with a 1-tile cache (forced eviction between every step), with an
   unbounded cache, and with the tiles loaded in either order.

The fixture is small enough (8 nodes, ~15 pieces) that expected costs can be hand-checked once and
then frozen; the monolithic oracle protects against drift afterwards.

---

## 11. Cross-tile parity tests (beyond the fixture)

Run on Atlanta cut into 16, 64 and 256 tiles (so boundaries cut everywhere), always against the
monolithic engine at the same commit.

| ID | Check | Tolerance / requirement |
|---|---|---|
| P1 build | edge, node, arc, ban, restricted/timed flag, speed, class, length multisets by key; node context columns | 0 differences (lengths, speeds exact; bearings within the stored quantisation, documented) |
| P2 search | 5,000 OD pairs stratified by tiles crossed (0, 1, 2, 3+; 1,000 each) plus 1,000 with an endpoint within 50 m of a cut | routing cost within 1e-3 s; edge key path identical when second-best gap > 1e-3 s; otherwise ETA within 1e-3 s |
| P3 boundary turns | all bans whose arc crosses a cut (count them), plus restricted-entry penalties at ghosts | every one produces the monolithic outcome |
| P4 snap | 20,000 points, 2,000 within 10 m of a cut | identical edge set and `frac` within 1e-6; exact-distance ties listed, not asserted |
| P5 metrics | ETA, free-flow ETA and distance for all P2 pairs | f64 test build: relative 1e-9; production columns (f32/f16): ETA 1e-4 relative, distance 1 m, and count of pairs whose path differs from f64 build must be 0 |
| P6 order | cache of 1 tile vs unbounded vs random tile order; 1 vs 2 workers | bitwise-identical outputs |
| P7 profile | car vs hgv on the same package, 1,000 pairs each | each equals its own monolithic oracle (the hgv oracle is a monolithic build with the hgv evaluator) |
| P8 traffic | Atlanta tiles inside a package that also contains a second synthetic metro | Atlanta ETAs unchanged (guards the global `urban`/`core` normaliser, R4) |

---

## 12. Go / no-go criteria (measurable)

All gates are measured, reported with the commit, host, kernel, disk class, and cgroup settings, and
**failures and exclusions are counted and reported, never dropped from the denominator**.

| Gate | Pass condition |
|---|---|
| **G0 baseline** | Reproduce 590 B/edge and per-query latency of today's engine on Atlanta; record `memory.peak` of one `Engine.load` + 100 routes |
| **G1 rule preservation** | `car@1` evaluator == current `car_access` on 100 % of a synthetic corpus and of all 1,010,903 Atlanta pieces (hash equal); car resident bytes/edge unchanged vs car-only build; union file size <= +3 %; count of car-denied/other-allowed edges reported |
| **G2 build parity** | P1 zero differences; rebuilding from a shuffled parquet gives byte-identical tiles |
| **G3 correctness** | fixture (section 10) all green; P2 100 %; P3 100 %; P4 100 % excluding listed ties |
| **G4 shortcut validity** | all negative tests rejected (wrong profile, tampered tile, stale params/time key); 0 unpacked edges disallowed for the profile across 10,000 unpacked routes |
| **G5 determinism** | P6 bitwise equal |
| **G6 memory (proxy)** | Atlanta as 64 tiles, batch mode, 2 workers: cgroup `memory.peak` <= 350 MB (vs 685 MB monolith), `oom_kill == 0`, ledger-vs-cgroup within 15 % |
| **G7a speed (multi-state)** | on a >= 15 M-edge multi-state package (not Atlanta extrapolated): mean <= 50 CPU-ms/trip, p99 <= 500 ms, cold start <= 30 s; time key quantisation: ETA deviation vs exact-minute oracle <= 0.5 % at p99 |
| **G7b overlay budget** | measured overlay bytes and build hours at that scale, extrapolated linearly in edges, fit the disk/time the operator can provide; reported, with the extrapolation explicitly labelled |
| **G8 I/O** | measured bytes read per trip and sustained MB/s extrapolate to <= the benchmark disk's measured sustained random-read rate x 0.5. Evaluated **at the required throughput** (owner decision, #123): (physical bytes read per trip) x (100,000 trips / 3,600 s) <= 0.5 x the disk's measured sustained random-read rate. A run that routes faster than the target reads faster for a shorter time; its burst rate is reported as context and does not fail G8 |
| **G9 national** (= #52) | 100,000 scattered/regional/long-distance trips, cold and warm, <= 3,600 s, `memory.peak` <= 1,000,000,000 B, swap off, oom 0, failures/exclusions separately counted, coverage gaps listed |

**No-go and fallback ladder** (decided on measured data, never silently):

- F1 smaller/larger tile target `T`, different cell size for level 2.
- F2 reduce `|K|` (fewer stored time keys) and report the measured ETA error of quantisation.
- F3 switch to the edge-based CH fallback for the static metric with exact re-timing of the unpacked
  path (route choice becomes static-metric optimal; **disclose the measured route-choice difference
  vs the traffic-aware oracle**; requires a decision from the owner because it changes semantics).
- F4 highway-skeleton approximation for long trips only: allowed only as a disclosed approximation
  with measured error; it does not satisfy "exact", so it cannot be presented as parity.
- Stop condition: if G6 or G7a cannot be met after F1-F3, report no-go with the measured numbers.

---

## 13. Work plan (small, independently mergeable)

1. Golden tests that pin `car_access`, prohibited transitions, snap and `Router.search` behaviour
   (section 3.6). No behaviour change.
2. `engine/access.py`: extract rule compile + profile evaluator; `graph.py` calls it with `car@1`;
   G1 hash equal. Introduce `hgv@1` in tests only.
3. Stable keys + canonical edge ordering in a **tile builder** that consumes the same parquet;
   monolithic reassembly equals `build_graph` output by key (G2 on the fixture first).
   *Status:* the streaming builder (`opennav/tiles/stream.py`; usage, measurements and the national
   estimate in [tile-usage.md](tile-usage.md)) writes the package in bounded memory. With graph build 2
   (`build_graph` takes node coordinates from the smallest `(segment id, piece, end)` piece end, moving
   87,126 of 435,503 Atlanta nodes by a median 1.8 cm, at most 2.98 m), the oracle, the in-memory tile
   builder and the streaming builder's default `--order canonical` are one rule: G2 is met on Atlanta
   (shuffled input byte-identical for both builders, the two builders byte-identical, P1 zero differences;
   [tile-gates.md](tile-gates.md)).
4. Two-tile fixture (section 10) with a pure-Python tile router (correctness only).
   *Status:* every item of section 10, car and `hgv@1`, is covered by tests (map in
   [tile-gates.md](tile-gates.md)); the tile builders write `hgv@1` packages (`--profile hgv@1`).
5. `Ledger` and `CgroupMeter` plus a measurement CLI (`opennav tiles measure`), usable on the
   monolithic engine to produce G0.
6. Atlanta-as-N-tiles builder, snapping and parity tests P1-P6.
   *Status:* P1-P6 measured on Atlanta at 16, 64 and 256 tiles, and P8 under national@1, with exact
   counts in [tile-gates.md](tile-gates.md). P8 passes end to end with R5 (5,000/5,000 identical with
   independent snaps), G2 with graph build 2, and P7 on tiles (car 981 + 1 exact tie + 18 same failure, hgv 936 + 64 same failure of 1,000 pairs each, under the P2 rules). Open: P5 for f32/f16
   columns.
7. Overlay builder + shortcut validity keys + negative tests (G4).
   *Status:* the native sidecar (pages, bounds, transit cores) carries the 7.5 validity key and fails
   closed. The negative tests are in CI, and 0 unpacked edges were disallowed in 12,035 Atlanta routes per
   cut ([tile-gates.md](tile-gates.md)). Both tile routers run a runtime allowed-edge check (`PathGuard`:
   every route in debug and tests, every 1,000th in production, with a counter), and hgv sidecars carry
   their own profile key.
8. Query kernel + multi-state package, G6/G7/G8 measurements (needs data download: **separate,
   approved step**, see 14).
   *Status:* **closed at `de32cda`** (all of review 2 merged). The final gate table is
   [multistate-results.md](multistate-results.md) section 19. It measures the 24,998,416-edge, 1,667-tile
   package (GA, AL, SC, TN, NC and fringes) with the recommended sidecar: v3 search cores, WP-B bounds, landmarks,
   components. That sidecar is byte-identical whether it is prepared as v3 directly or upgraded from v2, and v2 and
   v3 give identical routes on 2,991 trips. *Measured* on this host: G7a passes all four clauses (mean CPU 19.9-23.6
   ms/trip, p99 latency 63-76 ms, cold start 0.9-1.7 s, time-key deviation 0). G8 passes at ratio 0.46 by logical
   bytes per trip; physical reads on a cold national disk are measured on Linux only. G4 finds 0 disallowed edges
   in 14,323 multi-state routes. G5 gives one output for 1 worker, 2 processes and 2 threads. A rebuild with
   `--snap-order` is byte-identical to the package. On Atlanta with graph build 2, P1-P6 and G4 pass at 16, 64
   and 256 tiles, with exact ties listed (results section 19). G6 passes on Linux cgroup v2 only (106-131 MB
   against 350); the Windows figures are proxies. G7b is an *extrapolation* (~24 GB sidecar, 20-30 min on 14
   workers). With snap-order, multi-state P4 is exact: 0 snap differences in 41,184 points, against 690 tie-flagged
   differences without it. Every national figure remains an *estimate* until step 9.
9. Batch CLI, package verify/diff tools, then #52's national run.
   *Status:* the Lower 48 package (177.7 M directed edges, 11,848 tiles, 42.9 GB) builds in 54 min, and #52's
   100,000-trip run is measured in [national-results.md](national-results.md). On this machine's WSL2 VM with the
   cgroup v2 meter (`de32cda`, tighter bounds and v3 cores), the run follows the exact wsl-host.md recipe:
   delegated cgroup with `io`, cpuset pin, `read_ahead_kb=128`, and `drop_caches` before the cold run. **G9
   passes** cold and warm: 98,901 routed, 0 state-limit errors, 1,654 s cold and 1,622 s warm, `memory.peak`
   724.4 / 678.9 MB, 0 OOM kills. **G8 passes**, measured from `io.stat` at 0.24 of the budget. The host was
   shared during the run, and that is stated there. The Windows Job Object runs are proxies only.

---

## 14. Risks and open questions

R1 **Exact overlay may not meet 50 ms/trip or the disk plan.** The CRP-style estimates (7.4) are
order-of-magnitude. Mitigation: G7a/G7b on a multi-state package before any national build, with the
F1-F4 ladder. This is the largest schedule risk.

R2 **Time-dependent metric vs precomputed overlays.** Exactness holds per stored time key only.
Quantising `(weekday-class, minute)` to a small `K` changes ETAs; the size of that change is measured
(G7a). If the national task needs arbitrary per-trip departure times, the design needs a different
answer (per-trip re-timing of the unpacked path, F3) and the owner should rule on it.

R3 **Whole-package I/O.** Scattered destinations imply ~100 GB reads at 1 MB tiles (9.4). A slow
benchmark disk fails G8 regardless of CPU. The hardware spec belongs in the report.

R4 **Traffic model is Atlanta-shaped.** `urban()` normaliser and `core` are per loaded graph
(`profile.py:180-204`). A national build must define them **per metro cluster with stored columns**
(`urban`, `inbound`, `falloff`), reproducing Atlanta exactly (P8). Outside calibrated metros the
model is uncalibrated; the national report must say so and cannot present Atlanta fit statistics as
national accuracy. Open: how to define clusters (CBSA polygons would be a new data input and a
licensing/data-budget question).

R5 **Projection constants.** `Router._k` uses the median latitude of the loaded graph. A national
or per-tile `_k` changes distances/snap results slightly. The tile snap must use a documented
constant (per tile centre latitude) and P4 measures the difference against monolithic Atlanta; the
oracle may need a matching `_k` option to compare apples to apples.
*Resolved for national@1:* a point inside an anchor's box snaps with the anchor's `lat0` (the median
latitude of its nodes, as `Router._k` of a metro graph), else with its home tile's `proj_lat0`; other
packages keep the package `proj_lat0`. P8 then holds bitwise end to end; see
[tile-gates.md](tile-gates.md) for P8 and the multi-state snap counts.

R6 **Quantisation can flip routes.** Bearings (u16), traffic columns (f16) and times (f32) round;
turn thresholds (45/120/150/170 degrees) can flip on rare edges. P5 requires zero route differences
on the sample; if it fails, widen the column type for the offending field (the format records the
type per column).

R7 **Existing behaviours that are arguably bugs, preserved on purpose** (change only as versioned
profiles with measured effect): `vehicle`-conditioned turn bans apply to cars; `during` bans are
dropped; multi-hop restrictions are dropped; rule evaluation is order-dependent; snap tie-breaking
depends on build order (replaced by `edge_key` order in tiles, which can differ on exact ties).
Coverage gaps from these go in the national report.

R8 **Stable ids depend on GERS stability.** Overture can retire or split ids between releases;
`tiles diff` surfaces it, but cross-release comparisons of results are best-effort. Parity is
always same-release.

R9 **Memory accounting off-Linux.** The qualifying measurement requires Linux cgroup v2 with swap
off; the dev machine is Windows. Without a Linux host, G6/G9 cannot be certified; `Ledger` and
`SmapsMeter` are only proxies.

R10 **Dependencies.** A fast kernel likely needs a compiled extension or numba; that is a packaging
and licensing decision (the project is pure Python + scipy today). Not decided here.

R11 **Data budget and downloads.** National data and a multi-state package require downloads from
the public Overture bucket. Overture publishes parquet footers with row counts and bbox stats; a
**footer-only census** (existing `_rg_stats` path) would give real edge counts per state for a few
MB and should be the first approved data step; the $50 development data budget and the no-purchase
rule are unaffected by this design, which proposes none.

R12 **No tests currently pin turn-restriction behaviour.** Until step 1 of the work plan lands, any
claim of "parity with current" for bans is unverified.

R13 **Coverage gaps to record, not hide:** ferries and non-drivable classes (`CLASS_CODE` excludes
footway/path/track), segments with < 2 connectors or zero length (skipped in `build_graph`),
disconnected islands, areas where Overture lacks access/turn/speed data, and points beyond `R_max`
from a drivable road. Each is counted in the run report as an exclusion with a reason; no failed trip
is ever counted as a route.
