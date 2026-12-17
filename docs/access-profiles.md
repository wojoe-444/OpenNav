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

## Measured results

See the G1 and P7 tables below. They were measured on the local Atlanta segments
(357,000 rows, 1,010,903 car edges) on a Windows 11 laptop (8 cores, shared).
