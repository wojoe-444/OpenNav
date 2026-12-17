"""engine.access (profile evaluator), engine.union (union graph / package) and parity test P7 offline.

G1 (synthetic part): car@1 must equal today's `car_access` on 100 % of the corpus. The reference below is a
verbatim copy of `car_access` from before the extraction (commit c212efd), so the comparison does not
depend on the code under test. P7 (offline): car and hgv routed from the same union package, each equal to
its own monolithic oracle `build_graph(profile=...)`.
"""
from __future__ import annotations

import random
import struct
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from opennav.engine import access as A
from opennav.engine import graph as G
from opennav.engine.graph import build_graph, car_access
from opennav.engine.profile import CostModel, Params
from opennav.engine.search import Router
from opennav.engine.union import UnionGraph, build_union
from test_access_golden import access_corpus, graph_digest  # noqa: E402  (tests/ is on sys.path under pytest)

# --------------------------------------------------------------------------- frozen reference (c212efd)
_CAR_MODES = {"motor_vehicle", "car", "vehicle"}
_RESTRICTING_USING = {"at_destination", "as_customer", "to_deliver", "to_farm"}
_RESTRICTING_RECOGNIZED = {"as_private", "as_permitted", "as_employee", "as_customer"}


def _ref_applies(between, frac):
    return not between or (between[0] - 1e-9 <= frac <= between[1] + 1e-9)


def _ref_heading_ok(when, direction):
    h = (when or {}).get("heading")
    return h is None or h == direction


def _ref_car_mode(when):
    modes = (when or {}).get("mode")
    if not modes:
        return None
    return bool(set(modes) & _CAR_MODES)


def reference_car_access(rules, frac, direction):
    allowed, flags = True, 0
    for r in rules or []:
        when = r.get("when") or {}
        if not _ref_applies(r.get("between"), frac) or not _ref_heading_ok(when, direction):
            continue
        cm = _ref_car_mode(when)
        if cm is False:
            continue
        if when.get("vehicle"):
            continue
        conditional = bool(when.get("using") or when.get("recognized"))
        if r["access_type"] == "denied":
            if when.get("during"):
                flags |= 8
                continue
            if not conditional:
                allowed = False
        else:
            if conditional:
                using = set(when.get("using") or [])
                rec = set(when.get("recognized") or [])
                if using & _RESTRICTING_USING or rec & _RESTRICTING_RECOGNIZED:
                    flags |= 2
                    allowed = True
            elif cm is True:
                allowed = True
    return allowed, flags


# --------------------------------------------------------------------------- G1, synthetic corpus
def test_car1_equals_reference_on_the_whole_corpus():
    corpus = access_corpus()
    mismatches = [(rules, f, d) for rules, f, d in corpus
                  if A.evaluate_raw(A.CAR1, rules, f, d) != reference_car_access(rules, f, d)
                  or car_access(rules, f, d) != reference_car_access(rules, f, d)]
    assert len(corpus) == 24000 and mismatches == []


def test_compiled_path_equals_raw_path():
    for rules, f, d in access_corpus(n_lists=1500, seed=3):
        rs = A.compile_rules(rules)
        assert A.evaluate(A.CAR1, A.applicable(rs, f, d)) == reference_car_access(rules, f, d)


def test_car1_constants_match_the_graph_module():
    assert set(A.CAR1.modes) == G.CAR_MODES
    assert set(A.CAR1.restricting_using) == G.RESTRICTING_USING
    assert set(A.CAR1.restricting_recognized) == G.RESTRICTING_RECOGNIZED
    assert (A.F_RESTRICTED, A.F_TIMED) == (G.F_RESTRICTED, G.F_TIMED)


# --------------------------------------------------------------------------- hgv@1 semantics
def veh(dim, cmp, value, unit):
    return [{"dimension": dim, "comparison": cmp, "value": value, "unit": unit}]


def deny(**when):
    return {"access_type": "denied", "when": when or None}


@pytest.mark.parametrize("pred,hgv_denied", [
    (veh("height", "greater_than", 3.0, "m"), True),       # 4.0 m truck is taller
    (veh("height", "greater_than", 14, "ft"), False),      # 4.27 m limit
    (veh("height", "greater_than", 13, "ft"), True),       # 3.96 m limit
    (veh("weight", "greater_than", 10, "st"), True),       # 9,072 kg < 20 t
    (veh("weight", "greater_than", 25, "st"), False),      # 22,680 kg
    (veh("weight", "greater_than", 40000, "lb"), True),    # 18,144 kg
    (veh("weight", "greater_than_equal", 20, "t"), True),
    (veh("weight", "greater_than", 20, "t"), False),
    (veh("length", "greater_than", 40, "ft"), False),      # 12.19 m > 12.0 m truck
    (veh("length", "greater_than", 30, "ft"), True),
    (veh("axle_count", "greater_than", 2, None), True),
    (veh("axle_count", "greater_than", 4, None), False),
    (veh("height", "greater_than", 3.0, "furlong"), True),  # unknown unit: a deny applies (pessimistic)
    (veh("colour", "equal", "red", None), True),           # unknown dimension: likewise
    (veh("height", "greater_than", 3.0, "m") + veh("weight", "greater_than", 30, "t"), False),  # AND
])
def test_hgv_vehicle_predicates(pred, hgv_denied):
    rules = [deny(vehicle=pred)]
    assert A.evaluate_raw(A.HGV1, rules, 0.5, "forward") == (not hgv_denied, 0)
    assert A.evaluate_raw(A.CAR1, rules, 0.5, "forward") == (True, 0)  # car@1 ignores vehicle rules


def test_hgv_modes_order_timed_and_conditional():
    ev = lambda rules: A.evaluate_raw(A.HGV1, rules, 0.5, "forward")  # noqa: E731
    assert ev([deny(mode=["hgv"])]) == (False, 0)
    assert ev([deny(mode=["car"])]) == (True, 0)
    assert ev([deny(), {"access_type": "allowed", "when": {"mode": ["hgv"]}}]) == (True, 0)
    assert ev([{"access_type": "allowed", "when": {"mode": ["truck"]}}, deny()]) == (False, 0)
    assert ev([deny(during="Mo-Fr 07:00-09:00")]) == (True, A.F_TIMED)
    assert ev([{"access_type": "designated", "when": {"using": ["to_deliver"]}}]) == (True, A.F_RESTRICTED)
    # an allow with an unevaluable predicate does not apply (pessimistic)
    assert ev([deny(), {"access_type": "allowed", "when": {"mode": ["hgv"], "vehicle": veh("height", "less_than", 9, "furlong")}}]) == (False, 0)
    assert ev([deny(), {"access_type": "allowed", "when": {"mode": ["hgv"], "vehicle": veh("weight", "less_than", 30, "t")}}]) == (True, 0)


def test_bans_per_profile():
    b = lambda **kw: A.compile_ban({"sequence": [{"connector_id": "c", "segment_id": "s"}], "when": kw or None})  # noqa: E731
    high = veh("height", "greater_than", 3.0, "m")
    low = veh("height", "greater_than", 5.0, "m")
    assert A.ban_applies(A.CAR1, b()) and A.ban_applies(A.HGV1, b())
    assert A.ban_applies(A.CAR1, b(vehicle=low))            # car@1 quirk: vehicle bans apply to cars
    assert A.ban_applies(A.HGV1, b(vehicle=high)) and not A.ban_applies(A.HGV1, b(vehicle=low))
    assert not A.ban_applies(A.CAR1, b(mode=["hgv"])) and A.ban_applies(A.HGV1, b(mode=["hgv"]))
    assert not A.ban_applies(A.HGV1, b(during="Mo 08:00-09:00"))
    multi = A.compile_ban({"sequence": [{"connector_id": "c", "segment_id": "s"}, {"connector_id": "d", "segment_id": "t"}]})
    assert not A.ban_applies(A.CAR1, multi) and not A.ban_applies(A.HGV1, multi)


def test_profiles_are_versioned_and_hashed():
    assert A.CAR1.key == "car@1" and A.HGV1.key == "hgv@1" and A.get_profile("hgv@1") is A.HGV1
    assert A.CAR1.content_hash != A.HGV1.content_hash and len(A.CAR1.content_hash) == 64
    assert A.CAR1.content_hash == A.Profile("car", 1, modes=frozenset({"car", "vehicle", "motor_vehicle"}),
                                            restricting_using=A.CAR1.restricting_using,
                                            restricting_recognized=A.CAR1.restricting_recognized).content_hash
    with pytest.raises(ValueError):
        A.Profile("x", 1, frozenset(), frozenset(), frozenset(), timed_policy="deny_at")
    with pytest.raises(KeyError):
        A.get_profile("bus@1")


def test_residue_and_rule_table():
    rs = A.compile_rules([deny(vehicle=veh("height", "greater_than", 3.0, "m")), deny(mode=["foot"]),
                          deny(heading="backward")])
    assert A.needs_residue(A.applicable(rs, 0.5, "forward"))
    assert not A.needs_residue(A.applicable(A.compile_rules([deny(mode=["hgv"])]), 0.5, "forward"))
    assert A.needs_residue(A.applicable(A.compile_rules([deny(mode=["foot"])]), 0.5, "forward"))
    t = A.RuleTable()
    assert t.intern(()) == -1
    i = t.intern(rs[:1])
    assert t.intern(A.compile_rules([deny(vehicle=veh("height", "greater_than", 3.0, "m"))])) == i
    assert t.records[i][0]["vehicle"][0]["value_si"] == 3.0
    assert A.normalize_vehicle(veh("weight", "greater_than", 10, "st"))[0]["value_si"] == pytest.approx(9071.8474)


# --------------------------------------------------------------------------- union graph and P7 (offline)
def wkb(coords):
    return struct.pack("<BII", 1, 2, len(coords)) + b"".join(struct.pack("<dd", x, y) for x, y in coords)


def seg(id_, coords, conns, cls="residential", access=None, bans=None, dests=None, speed=None):
    return {"id": id_, "names": {"primary": f"Road {id_}"}, "class": cls, "subclass": None,
            "connectors": [{"connector_id": c, "at": a} for c, a in conns], "road_flags": None,
            "access_restrictions": access, "speed_limits": speed, "prohibited_transitions": bans,
            "routes": None, "destinations": dests, "geometry": wkb(coords)}


LOW_BRIDGE = veh("height", "greater_than", 13, "ft")
WEIGHT_LIMIT = veh("weight", "greater_than", 10, "st")


def truck_town(rng, nx=9, ny=7, step=0.004):
    """Grid with car-only (low bridge, weight limit, no-trucks), truck-only (car-denied hgv-allowed),
    one-ways, private gates, bans (plain, truck-only, vehicle-conditioned) and signs."""
    rows = []
    nid = lambda i, j: f"n{i}_{j}"  # noqa: E731
    pt = lambda i, j: (-84.4 + i * step + 0.0003 * ((i * 7 + j * 3) % 5), 33.7 + j * step)  # noqa: E731
    for i in range(nx):
        for j in range(ny):
            for di, dj in ((1, 0), (0, 1)):
                a, b = (i, j), (i + di, j + dj)
                if b[0] >= nx or b[1] >= ny:
                    continue
                sid = f"s{i}_{j}_{di}"
                acc, cls, bans, dests = None, "residential", None, None
                x = rng.random()
                if x < 0.10:
                    acc = [deny(heading=rng.choice(["forward", "backward"]))]
                elif x < 0.14:
                    acc = [{"access_type": "allowed", "when": {"recognized": ["as_private"]}}]
                elif x < 0.22:
                    acc = [deny(mode=["car"]), {"access_type": "allowed", "when": {"mode": ["hgv"]}}]
                elif x < 0.30:
                    acc = [deny(vehicle=LOW_BRIDGE)]
                elif x < 0.36:
                    acc = [deny(vehicle=WEIGHT_LIMIT, heading="forward")]
                elif x < 0.42:
                    acc = [deny(mode=["hgv"])]
                elif x < 0.45:
                    acc = [deny(), {"access_type": "allowed", "when": {"mode": ["hgv"], "vehicle": veh("weight", "less_than", 30, "t")}}]
                if j in (2, 5) and di == 1:
                    cls = "primary"
                nb = f"s{b[0]}_{b[1]}_0"
                y = rng.random()
                if b[0] + 1 < nx and di == 1:
                    if y < 0.12:
                        bans = [{"sequence": [{"connector_id": nid(*b), "segment_id": nb}], "when": {"heading": "forward"}}]
                    elif y < 0.20:
                        bans = [{"sequence": [{"connector_id": nid(*b), "segment_id": nb}], "when": {"heading": "forward", "mode": ["hgv"]}}]
                    elif y < 0.28:
                        bans = [{"sequence": [{"connector_id": nid(*b), "segment_id": nb}], "when": {"heading": "forward", "vehicle": LOW_BRIDGE}}]
                    elif y < 0.45:
                        dests = [{"to_segment_id": nb, "from_connector_id": nid(*b), "to_connector_id": nid(*b),
                                  "labels": [{"type": "street", "value": f"Town {i}"}]}]
                mid = ((pt(*a)[0] + pt(*b)[0]) / 2 + 0.0002 * rng.random(), (pt(*a)[1] + pt(*b)[1]) / 2)
                rows.append(seg(sid, [pt(*a), mid, pt(*b)], [(nid(*a), 0), (nid(*b), 1)], cls=cls, access=acc,
                                bans=bans, dests=dests,
                                speed=[{"max_speed": {"value": 35 + 10 * (cls == "primary"), "unit": "mph"}}]))
    return rows


@pytest.fixture(scope="module")
def town(tmp_path_factory):
    d = tmp_path_factory.mktemp("trucktown")
    path = d / "s.parquet"
    pq.write_table(pa.Table.from_pylist(truck_town(random.Random(5))), path)
    u = build_union(path, log=lambda *_: None)
    u.save(d / "pkg")
    return dict(path=path, dir=d, union=u, pkg=UnionGraph.load(d / "pkg", mmap=True, verify=True),
                car=build_graph(path, log=lambda *_: None),
                hgv=build_graph(path, log=lambda *_: None, profile=A.HGV1))


def test_union_layout_and_counts(town):
    u, car, hgv = town["union"], town["car"], town["hgv"]
    c = u.counts()
    assert c["group_a"] == car.n_edges and c["edges[hgv@1]"] == hgv.n_edges
    assert c["group_b"] > 0 and c["union_edges"] == car.n_edges + c["group_b"]
    assert len(hgv.banned) != len(car.banned) or hgv.banned != car.banned
    assert hgv.meta["access_profile"] == "hgv@1" and "access_profile" not in car.meta
    # every union edge is allowed by some profile; group B is exactly car-denied / hgv-allowed
    in_hgv = np.zeros(u.n_edges, bool)
    in_hgv[u.edges_of("hgv@1")] = True
    assert in_hgv[u.n_active:].all()
    # the hgv graph really differs from the car graph in both directions
    keys = lambda g: {(g.seg_ids[g.seg_idx[e]], int(g.piece_idx[e]), bool(g.forward[e])) for e in range(g.n_edges)}  # noqa: E731
    assert keys(hgv) - keys(car) and keys(car) - keys(hgv)


@pytest.mark.parametrize("source", ["union", "pkg"])
def test_views_equal_their_monolithic_oracles(town, source):
    u = town[source]
    assert graph_digest(u.view("car@1")) == graph_digest(town["car"])
    assert graph_digest(u.view("hgv@1")) == graph_digest(town["hgv"])


def test_car_view_is_a_prefix_slice_of_the_package(town):
    u = town["pkg"]
    v = u.view("car@1")
    for name in ("src", "length_m", "flags", "geom"):
        col = getattr(v, name)
        assert np.shares_memory(col, u.cols[name]), name
    assert v.n_edges == u.n_active and v.geom_off[-1] == len(v.geom)


def test_package_fails_closed_on_profile_change(town, tmp_path):
    import json
    import shutil
    shutil.copytree(town["dir"] / "pkg", tmp_path / "pkg")
    m = json.loads((tmp_path / "pkg" / "union.json").read_text())
    m["profiles"][1]["content_hash"] = "0" * 64
    (tmp_path / "pkg" / "union.json").write_text(json.dumps(m))
    with pytest.raises(ValueError, match="another definition"):
        UnionGraph.load(tmp_path / "pkg")
    (tmp_path / "pkg" / "cols" / "length_m.npy").write_bytes(b"x" * 10)
    m["profiles"][1]["content_hash"] = A.HGV1.content_hash
    (tmp_path / "pkg" / "union.json").write_text(json.dumps(m))
    with pytest.raises(ValueError, match="SHA-256"):
        UnionGraph.load(tmp_path / "pkg", verify=True)


def route_all(g, pairs, when):
    r = Router(g, CostModel(g, Params()))
    out = []
    for o, d in pairs:
        try:
            src, dst = r.snap(*o), r.snap(*d)
            (p,) = r.search(src, dst, when, traffic=when is not None, alternatives=0)
        except ValueError as e:
            out.append(("fail", str(e)))
            continue
        t, turns = r.path_times(p)
        out.append(([(g.seg_ids[g.seg_idx[e]], int(g.piece_idx[e]), bool(g.forward[e])) for e in p.edges],
                    p.cost, float((t + turns).sum())))
    return out


@pytest.mark.parametrize("when", [None, datetime(2026, 11, 18, 8, 0, tzinfo=ZoneInfo("America/New_York"))])
def test_p7_car_and_hgv_from_one_package_equal_their_oracles(town, when):
    rng = random.Random(77)
    pairs = [((33.7 + rng.uniform(0, 0.024), -84.4 + rng.uniform(0, 0.032)),
              (33.7 + rng.uniform(0, 0.024), -84.4 + rng.uniform(0, 0.032))) for _ in range(60)]
    pkg = town["pkg"]
    car_pkg, car_ora = route_all(pkg.view("car@1"), pairs, when), route_all(town["car"], pairs, when)
    hgv_pkg, hgv_ora = route_all(pkg.view("hgv@1"), pairs, when), route_all(town["hgv"], pairs, when)
    assert car_pkg == car_ora and hgv_pkg == hgv_ora
    assert sum(1 for x in car_pkg if x[0] != "fail") >= 50 and sum(1 for x in hgv_pkg if x[0] != "fail") >= 40
    # the two profiles really route differently on this town
    assert sum(1 for a, b in zip(car_pkg, hgv_pkg) if a[0] != b[0]) >= 10


def test_vehicle_metadata_uses_hgv1(town):
    from opennav.tiles.vehicle import scan_vehicle_rules
    meta = scan_vehicle_rules(town["path"])
    u = town["union"]
    assert len(meta.x_edges) == u.n_edges - u.n_active
    car, hgv = town["car"], town["hgv"]
    keys = lambda g: {(g.seg_ids[g.seg_idx[e]], int(g.piece_idx[e]), bool(g.forward[e])) for e in range(g.n_edges)}  # noqa: E731
    assert meta.hgv_denied_car_edges == keys(car) - keys(hgv)
    assert {(x["seg"], x["piece"], x["forward"]) for x in meta.x_edges} == keys(hgv) - keys(car)
