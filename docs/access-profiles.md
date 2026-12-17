# Access profiles: one evaluator for car, hgv and tile builders

Implements work-plan steps 1–2 of [national-tiles.md](national-tiles.md) (#56): golden tests that pin today's
car behaviour, an access evaluator extracted into `opennav/engine/access.py`, the versioned profiles `car@1` and
`hgv@1`, and a union graph (`opennav/engine/union.py`) that keeps every edge any profile may use. Gate G1 and
parity test P7 are measured below. Nothing here changes what a car route is.

## API for builders

```python
from opennav.engine import access as A

rules = A.compile_rules(seg["access_restrictions"])   # tuple[Rule]: profile-neutral, stored order
app = A.applicable(rules, frac, direction)            # `between` covers frac, `heading` matches
allowed, flags = A.evaluate(A.CAR1, app)              # flags: A.F_RESTRICTED | A.F_TIMED
hgv_ok, hgv_flags = A.evaluate(A.HGV1, app)           # same rules, another profile
A.evaluate_raw(profile, raw_rules, frac, direction)   # the three calls above in one

ban = A.compile_ban(prohibited_transition)
A.ban_applies(profile, ban)                           # keep this ban for this profile?

A.needs_residue(app)        # True: keep the raw rules with the edge (vehicle, during, unknown modes)
table = A.RuleTable(); ref = table.intern(app_subset); table.records   # interned JSON records for a tile header
A.CAR1.key, A.CAR1.content_hash                       # "car@1", SHA-256 of the full definition
A.get_profile("hgv@1"), A.PROFILES
```

* `frac` is the piece midpoint as a fraction of the segment; `direction` is `"forward"` or `"backward"`
  along the segment's digitised direction. This is how `build_graph` calls it.
* Compile once per segment and evaluate per directed piece and profile. Everything is pure Python with no
  I/O. A streaming builder can call it per row group.
* A builder that stores per-profile data should key it by `profile.key` and `profile.content_hash`. The
  union package refuses to load when a stored hash differs from the code's definition, and overlay
  validity keys (design 7.5) need the same rule.
* Monolithic reference for what a builder must emit: `engine.union.build_union(parquet, (CAR1, HGV1))`
  lays edges out as `[A | B]`. A holds the car-allowed edges and B the edges only other profiles allow,
  each group in build order. Per-profile data is kept separately: an allow bitmap, the flags that differ
  from car, and the bans.
  `view(key)` returns the `RoadGraph` a profile routes on. `save`/`load` write and read plain `.npy`
  columns plus `union.json`, memory-mapped on load.
* `build_graph(parquet, profile=A.HGV1)` is the monolithic hgv oracle. Its graph carries
  `meta["access_profile"] = "hgv@1"`. Car graphs are unchanged and carry no such key.

## Profiles

**`car@1`** is today's `car_access` and ban filter, bit for bit:

* rules that name only non-car modes are skipped;
* every rule with `when.vehicle` is skipped;
* a deny with `when.during` sets `F_TIMED` and leaves the edge allowed;
* rule order matters, and a mode-less unconditional `allowed` does not re-allow;
* bans are single-hop only; `during` bans and non-car-mode bans are dropped;
* `when.vehicle` is not checked on bans, so a truck-only ban applies to cars. This is the inherited
  quirk from design R7, kept on purpose; changing it means a `car@2`.

**`hgv@1`** uses the same rule-order skeleton with these differences:

* Modes: `{motor_vehicle, vehicle, hgv, truck}`.
* `when.vehicle` predicates are evaluated against a fixed truck: height 4.0 m and weight 20,000 kg
  (from the design), plus width 2.55 m, length 12.0 m and 3 axles. The design names only height and
  weight; Atlanta's rules also use `length` (710) and `axle_count` (234).
* A rule's predicates must all hold for the rule to apply.
* A predicate that cannot be evaluated (unknown unit or dimension) is resolved pessimistically: a deny
  or ban applies, an allow does not.
* Units: m, cm, km, ft, in, yd, mi; kg, g, t, lb, oz, `st` (US short ton) and `lt` (long ton). The old
  prototype did not know `st`, the most common weight unit in Atlanta (623 predicates).
* Bans with `when.vehicle` are evaluated for this truck.
* `during` follows the `flag` policy, as for car@1. Time-dependent closure (`deny_at(t)`) is not
  implemented, and a `Profile` with another timed policy is rejected. Atlanta has 4 `during` rules.

hgv@1 proves that restrictions are preserved. It is not a truck product: speeds, turn costs and ETAs are the
car's.

`tiles/vehicle.py` now uses the evaluator. Its `x_edges` are car@1-denied, hgv@1-allowed pieces, and the
new `hgv_denied_car_edges` lists car edges the truck may not use. The old `heavy_access` prototype is now a
thin wrapper over hgv@1.

## Golden tests (step 1)

`tests/test_access_golden.py` was committed before any code moved and passed on the unchanged code at
`c212efd`. It pins:

* `car_access` on a synthetic corpus of 24,000 evaluations: 20,180 allowed, 3,451 `F_RESTRICTED`,
  873 `F_TIMED`;
* 20 readable branch cases;
* prohibited transitions on a star network: single hop, `during`, mode, vehicle quirk, `heading`,
  `final_heading`, unknown target, ban onto a denied edge;
* `build_graph`, `Router.snap` and `Router.search` on a generated town (digests).

The Atlanta part is opt-in (`OPENNAV_ATLANTA_GOLDEN=1`, about 5 min). It is skipped unless the local parquet
is the one frozen (SHA-256 `9920b7a2…`).

`tests/test_access.py` compares car@1 with a verbatim copy of the old `car_access` on the whole corpus. It
also tests hgv@1, bans, profile hashing, the union layout and package, and P7 on a 207-edge truck town.
P7 here runs on the monolithic union package. Tile-level P7 (one tile package per profile, `--profile
hgv@1`) is in `tests/test_tile_hgv.py` and measured on Atlanta in [tile-gates.md](tile-gates.md).

## Measured results (G1)

Measured on the local Atlanta segments (357,000 rows; parquet SHA-256 `9920b7a2...`) on a shared Windows 11
laptop with 8 cores, using Python 3.12, one run per row unless stated. The base for comparison is the code at
`c212efd`. The scripts lived in the session scratchpad.

| Check | Result |
|---|---|
| car@1 vs the old `car_access`, synthetic corpus | 24,000 / 24,000 equal (100 %) |
| car@1 vs the old `car_access`, every Atlanta directed piece | 1,083,348 evaluated, **0 mismatches**; 1,010,903 allowed |
| Atlanta access digest, graph digest, ban digest vs base code | equal (`866e155e...`, `10c9107f...`, `3b9833fd...`; 4,209 bans). Graph build 2 later moved node coordinates (docs/tile-gates.md, G2): the graph digest is now `62ea326a...`; access and ban digests unchanged |
| Car view of the union package vs base `build_graph` | graph digest equal |
| hgv view of the union package vs `build_graph(profile=HGV1)` | graph digest equal (`fa418626...`; 1,006,356 edges, 4,101 bans) |
| **Car-denied, hgv-allowed directed pieces (group B)** | **2,556** |
| Car-allowed, hgv-denied directed pieces | 7,103 |
| Directed pieces whose rules need run-time residue | 46,438 (4.3 %) |
| Union package vs car-only package, same format | 157,852,712 vs 157,182,692 bytes, **+0.43 %** |
| Car runtime resident (working set) loaded from union vs car-only package | see below: equal within run-to-run noise |

Car resident memory was measured in fresh processes, two runs each. Each run memory-mapped the package, built
the car view, touched the car columns, then built `CostModel` and `Router` and computed weights. Working set,
in MB:

| Package | Start | Car columns touched | After Router | Peak |
|---|---:|---:|---:|---:|
| union, run 1 / 2 | 90.6 / 90.5 | 212.1 / 211.5 | 872.4 / 886.1 | 1,327.0 / 1,326.6 |
| car-only, run 1 / 2 | 91.9 / 90.6 | 212.6 / 213.3 | 881.2 / 890.2 | 1,326.6 / 1,326.8 |

The car view is a prefix slice of the union columns (no copy), so group B pages are never read for a car load.
The difference between packages (-9 to +5 MB after the Router) is smaller than the difference between runs of
the same package. This is a Windows working-set proxy, not a cgroup measurement (design R9).

The first package encoding stored the hgv member list as int64 and hgv flags as int32 for every edge. That
measured **+8.0 %** (169,794,611 bytes) and failed the 3 % limit. The shipped encoding uses an allow bitmap,
only the flags that differ from car, and the build positions of the 2,556 group-B edges.

The Atlanta builds peaked at about 2.4-2.5 GB working set, the same for car-only and union, because the whole
parquet is read as Python objects.

## Measured results (P7, Atlanta)

The 1,000 origin/destination pairs were random graph nodes (seed 56007), each jittered by up to 0.0004 degrees.
Even-numbered pairs ran in free flow and odd-numbered pairs with traffic at Tue 08:00 local. The search used
`Router.search` with `alternatives=0`, and each run was a separate process. Car and hgv were both routed from
the same union package (`view("car@1")`, `view("hgv@1")`). Each was compared with its own monolithic oracle:
for car, the `graph.pkl` built by the **base code at `c212efd`**; for hgv, `build_graph(parquet,
profile=HGV1)`. A result is identical when the edge-key path, routing cost and ETA are exactly equal, or when
both runs fail with the same error.

| Profile | Pairs | Identical to its oracle | Routed | No route (identical in both) | Worst cost difference |
|---|---:|---:|---:|---:|---:|
| car@1 | 1,000 | **1,000** | 980 | 20 (18 disconnected, 2 no non-highway road within 64 vertices) | 0.0 s |
| hgv@1 | 1,000 | **1,000** | 945 | 55 (53 disconnected, the same 2 snap failures) | 0.0 s |

The two profiles really differ on this data. Of the 945 pairs both routed, 489 take a different path. The
median hgv/car ETA ratio on those pairs is 1.085, because hgv@1 uses car speeds and only the route changes.
Another 35 pairs route for car and not for hgv, and none the other way.

Each run took 12-13 minutes for 1,000 searches, with a peak working set of about 1.0-1.3 GB. This is the
monolithic O(graph) search; P7 checks correctness, not speed.

P7 on tiles (an hgv@1 tile package next to the car package, each against its own graph build 2 oracle) is
measured in [tile-gates.md](tile-gates.md): car 981 identical paths + 1 exact-tie alternative + 18 same
failure, hgv 936 identical + 64 same failure, under the P2 rules (costs within 5.5e-12 s, not bitwise).
