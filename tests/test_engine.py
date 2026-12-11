"""Offline tests for the OpenNav engine on a tiny synthetic Overture-shaped network."""
from __future__ import annotations

import struct
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from opennav.engine.graph import F_RESTRICTED, build_graph, car_access
from opennav.engine.guidance import abbreviate, ref_direction
from opennav.engine.profile import CostModel, Params
from opennav.engine.search import Path, Router, Snap, traversed_fractions
from opennav.models import Route, RouteRequest, RouteResult, Step
from opennav.providers.opennav_local import OpenNavProvider
from opennav.scoring import coverage, norm_road, score, summary_score


def wkb(coords):
    return struct.pack("<BII", 1, 2, len(coords)) + b"".join(struct.pack("<dd", x, y) for x, y in coords)


def seg(id_, coords, conns, cls="residential", name=None, access=None, routes=None, speed=None, subclass=None):
    return {
        "id": id_, "names": {"primary": name} if name else None, "class": cls, "subclass": subclass,
        "connectors": [{"connector_id": c, "at": a} for c, a in conns], "road_flags": None,
        "access_restrictions": access, "speed_limits": speed, "prohibited_transitions": None,
        "routes": routes, "destinations": None, "geometry": wkb(coords),
    }


# A 3x2 grid (lon, lat). Bottom row is a fast primary road "Main Street" (US-41),
# top row a residential street, plus a private shortcut in the middle.
#   A(0,1) -- B(1,1) -- C(2,1)
#   |          |         |
#   D(0,0) -- E(1,0) -- F(2,0)
S = 0.01  # ~1 km


def network(tmp_path):
    P = {"A": (0, S), "B": (S, S), "C": (2 * S, S), "D": (0, 0), "E": (S, 0), "F": (2 * S, 0)}
    rows = [
        seg("AB", [P["A"], P["B"]], [("A", 0), ("B", 1)], name="Oak Lane"),
        seg("BC", [P["B"], P["C"]], [("B", 0), ("C", 1)], name="Oak Lane"),
        seg("DE", [P["D"], P["E"]], [("D", 0), ("E", 1)], cls="primary", name="Main Street",
            routes=[{"network": "US:US", "ref": "41"}], speed=[{"max_speed": {"value": 45, "unit": "mph"}}]),
        seg("EF", [P["E"], P["F"]], [("E", 0), ("F", 1)], cls="primary", name="Main Street",
            routes=[{"network": "US:US", "ref": "41"}], speed=[{"max_speed": {"value": 45, "unit": "mph"}}]),
        seg("AD", [P["A"], P["D"]], [("A", 0), ("D", 1)], name="First Avenue"),
        seg("BE", [P["B"], P["E"]], [("B", 0), ("E", 1)], name="Gate Road",
            access=[{"access_type": "allowed", "when": {"using": ["at_destination"]}, "between": None}]),
        seg("CF", [P["C"], P["F"]], [("C", 0), ("F", 1)], name="Third Avenue",
            access=[{"access_type": "denied", "when": {"heading": "backward"}, "between": None}]),  # one-way C->F
        seg("FOOT", [P["A"], P["F"]], [("A", 0), ("F", 1)], cls="footway"),
    ]
    path = tmp_path / "segments.parquet"
    pq.write_table(pa.Table.from_pylist(rows), path)
    return build_graph(path, log=lambda *_: None)


@pytest.fixture()
def engine(tmp_path):
    g = network(tmp_path)
    p = Params()
    model = CostModel(g, p)
    return g, model, Router(g, model)


def test_graph_access_rules(engine):
    g, _, _ = engine
    names = {g.seg_ids[s] for s in g.seg_idx}
    assert "FOOT" not in names  # footways are not drivable
    cf = [e for e in range(g.n_edges) if g.seg_ids[g.seg_idx[e]] == "CF"]
    assert len(cf) == 1 and g.forward[cf[0]]  # one-way
    be = [e for e in range(g.n_edges) if g.seg_ids[g.seg_idx[e]] == "BE"]
    assert len(be) == 2 and all(g.flags[e] & F_RESTRICTED for e in be)
    assert g.refs[g.ref_idx[cf[0]]] if g.ref_idx[cf[0]] >= 0 else True


def test_car_access_variants():
    assert car_access([{"access_type": "denied", "when": None}], 0.5, "forward") == (False, 0)
    assert car_access([{"access_type": "denied", "when": {"mode": ["hgv"]}}], 0.5, "forward")[0]
    ok, fl = car_access([{"access_type": "allowed", "when": {"recognized": ["as_private"]}}], 0.5, "forward")
    assert ok and fl & F_RESTRICTED


def test_route_prefers_main_road_and_avoids_private(engine):
    g, model, router = engine
    src = router.snap(S * 0.98, 0.0005)  # near A on First Avenue
    dst = router.snap(0.0002, 2 * S - 0.0005)  # near F on Main Street
    paths = router.search(src, dst, None, traffic=False, alternatives=2)
    used = [g.seg_ids[g.seg_idx[e]] for e in paths[0].edges]
    assert "BE" not in used  # restricted shortcut not used as a through route
    assert used[-1] == "EF"


def test_provider_end_to_end(engine):
    g, model, router = engine

    class Eng:
        pass

    eng = Eng()
    eng.graph, eng.model, eng.router = g, model, router
    req = RouteRequest("x", "y", departure=datetime(2026, 11, 18, 8, tzinfo=ZoneInfo("America/New_York")))
    res = OpenNavProvider(traffic_model=True).route_points(eng, req, (S * 0.5, 0.0001), (0.0002, 2 * S - 0.0005))
    best = res.best
    assert best.steps[0].maneuver == "DEPART"
    assert best.steps[0].instruction.startswith("Head south on First Ave")
    assert any("US-41 E/Main St" == s.road for s in best.steps)
    assert best.duration_s >= best.static_duration_s > 0
    assert "Main St" in best.summary or "US-41" in best.summary
    # round trip through the stored-dict form
    again = RouteResult.from_dict(res.to_dict())
    assert again.best.summary == best.summary and len(again.best.steps) == len(best.steps)


def test_abbreviations_and_directions():
    assert abbreviate("Hillsdale Parkway Southeast", keep_dir_suffix=False) == "Hillsdale Pkwy"
    assert abbreviate("Windy Hill Road Southeast") == "Windy Hill Rd SE"
    assert abbreviate("South Terminal Parkway") == "S Terminal Pkwy"
    assert ref_direction("I-85", 200) == "S"
    assert ref_direction("I-20", 265) == "W"


def _route(points, minutes, summary, steps=()):
    return Route(duration_s=minutes * 60, distance_m=1000.0 * len(points), summary=summary,
                 static_duration_s=minutes * 55, geometry=points,
                 steps=[Step(instruction=t, distance_m=100, duration_s=10, road=r, maneuver=m) for t, r, m in steps])


def test_scoring_identical_and_different():
    a = [(33.0 + i * 0.001, -84.0) for i in range(50)]
    b = [(33.0, -84.0 + i * 0.001) for i in range(50)]
    assert coverage(a, a) == pytest.approx(1.0)
    assert coverage(a, b) < 0.1
    steps = [("Head north on Oak Ln", "Oak Ln", "DEPART"), ("Merge onto I-285 W", "I-285 W", "MERGE")]
    req = RouteRequest("o", "d")
    truth = RouteResult(req, "google", [_route(a, 30, "I-285 W", steps), _route(b, 33, "I-75 S")])
    same = RouteResult(req, "opennav", [_route(a, 30, "I-285 S", steps), _route(b, 33, "I-75 S")])
    s = score(same, truth)
    assert s.total > 95
    swapped = RouteResult(req, "opennav", [_route(b, 30, "I-75 S"), _route(a, 33, "I-285 W", steps)])
    assert score(swapped, truth).metrics["ranking"] < 0.5
    assert norm_road("Hillsdale Parkway Southeast") == "hillsdale pkwy"
    assert summary_score("I-75 S and I-85 S", "I-75 S and I-85 S") == 1.0


# ---- traversed fractions on the first/last edge (issue #5)
class _Model:
    """Just enough of CostModel for Router.path_times / path_free_times."""

    def __init__(self, free_time, turn_s=0.0):
        self.free_time = free_time
        self.turn_s = turn_s

    def turn_costs(self, e_in, e_out, routing=True):
        return np.full(len(e_in), self.turn_s)


def _stub_router(free, traffic, turn_s=0.0):
    r = Router.__new__(Router)  # skip graph indexing: only the per-edge arrays matter here
    r.model = _Model(np.array(free, dtype=float), turn_s)
    r.edge_time = np.array(traffic, dtype=float)
    return r


def test_traversed_fractions_helper():
    assert traversed_fractions(1, 0.25, 0.75) == pytest.approx([0.5])
    assert traversed_fractions(1, 0.0, 1.0) == pytest.approx([1.0])
    assert traversed_fractions(2, 0.25, 0.75) == pytest.approx([0.75, 0.75])
    assert traversed_fractions(4, 0.1, 0.6) == pytest.approx([0.9, 1.0, 1.0, 0.6])


def test_single_edge_scaled_once_for_time():
    # 1,000 m edge: 100 s free flow, 140 s with traffic; the trip drives its middle half.
    r = _stub_router(free=[100.0], traffic=[140.0])
    p = Path(edges=[0], cost=0.0, start_frac=0.25, end_frac=0.75)
    times, turns = r.path_times(p)
    assert times == pytest.approx([70.0])  # was 52.5 s (140 * 0.75 * 0.5)
    assert turns == pytest.approx([0.0])
    assert r.path_free_times(p) == pytest.approx([50.0])  # was 37.5 s
    assert r.edge_time[0] == 140.0 and r.model.free_time[0] == 100.0  # arrays not mutated


def test_multi_edge_times_keep_turn_delay_unscaled():
    r = _stub_router(free=[100.0, 200.0, 300.0], traffic=[140.0, 220.0, 360.0], turn_s=5.0)
    free0, traffic0 = r.model.free_time.copy(), r.edge_time.copy()
    p = Path(edges=[0, 1, 2], cost=0.0, start_frac=0.25, end_frac=0.5)
    times, turns = r.path_times(p)
    assert times == pytest.approx([140 * 0.75, 220.0, 360 * 0.5])
    assert turns == pytest.approx([0.0, 5.0, 5.0])  # real turn delay, not scaled by the partial edges
    assert r.path_free_times(p) == pytest.approx([75.0, 200.0, 150.0])
    assert (r.model.free_time == free0).all() and (r.edge_time == traffic0).all()


def test_single_edge_route_reports_half_the_edge(engine):
    """End to end: a trip over the middle half of one edge reports half its length and time."""
    g, model, router = engine

    class Eng:
        pass

    eng = Eng()
    eng.graph, eng.model, eng.router = g, model, router
    # 0.25 -> 0.75 of the one-way Third Avenue edge (C -> F), which runs south along lon = 2S
    o, d = (S * 0.75, 2 * S), (S * 0.25, 2 * S)
    s, t = router.snap(*o), router.snap(*d)
    cf = [e for e in range(g.n_edges) if g.seg_ids[g.seg_idx[e]] == "CF"][0]
    fs, ft = dict(s.edges)[cf], dict(t.edges)[cf]
    assert (ft - fs) == pytest.approx(0.5, abs=0.02)

    edge_m = float(g.length_m[cf])
    res = OpenNavProvider(traffic_model=False, alternatives=0).route_points(
        eng, RouteRequest("x", "y"), o, d)
    best = res.best
    assert best.distance_m == pytest.approx((ft - fs) * edge_m, rel=1e-6)
    assert best.duration_s == pytest.approx((ft - fs) * model.free_time[cf], rel=1e-6)
    assert best.static_duration_s == pytest.approx(best.duration_s)
    assert sum(st.distance_m for st in best.steps) == pytest.approx(best.distance_m, rel=1e-6)
    assert sum(st.duration_s for st in best.steps) == pytest.approx(best.duration_s, rel=1e-6)


# ---- no backwards shortcut on the same directed edge (issue #6)
ONE_WAY = [{"access_type": "denied", "when": {"heading": "backward"}, "between": None}]


def _graph(tmp_path, rows):
    path = tmp_path / "segments.parquet"
    pq.write_table(pa.Table.from_pylist(rows), path)
    return build_graph(path, log=lambda *_: None)


def _edge(g, seg_id, forward=True):
    (e,) = [e for e in range(g.n_edges) if g.seg_ids[g.seg_idx[e]] == seg_id and bool(g.forward[e]) == forward]
    return e


def _snap(*edges_fracs):
    return Snap(lat=0.0, lon=0.0, dist_m=0.0, edges=[(int(e), float(f)) for e, f in edges_fracs])


def _recomputed_cost(router, p):
    """Routing cost rebuilt from scratch: driven share of each edge plus the turn costs between edges."""
    e = np.array(p.edges)
    cost = float((router.edge_time[e] * traversed_fractions(len(e), p.start_frac, p.end_frac)).sum())
    if len(e) > 1:
        cost += float(router.model.turn_costs(e[:-1], e[1:], routing=True).sum())
    return cost


def _assert_valid(router, paths):
    for p in paths:
        assert p.cost >= 0
        assert p.cost == pytest.approx(_recomputed_cost(router, p), rel=1e-9, abs=1e-6)
        if len(p.edges) == 1:
            assert p.end_frac >= p.start_frac  # never a one-edge trip that drives backwards
    assert all(paths[0].cost <= p.cost + 1e-9 for p in paths[1:])


def test_bidirectional_destination_behind_origin_takes_reverse_edge(engine):
    g, _, router = engine
    fwd, rev = _edge(g, "AB", True), _edge(g, "AB", False)
    behind = router.search(_snap((fwd, 0.8), (rev, 0.2)), _snap((fwd, 0.2), (rev, 0.8)), None, traffic=False)
    best = behind[0]
    assert best.edges == [rev]
    assert (best.start_frac, best.end_frac) == (0.2, 0.8)
    assert best.cost == pytest.approx(0.6 * router.edge_time[rev])  # 60% of the reverse edge, not negative
    _assert_valid(router, behind)

    ahead = router.search(_snap((fwd, 0.2), (rev, 0.8)), _snap((fwd, 0.8), (rev, 0.2)), None, traffic=False)
    assert ahead[0].edges == [fwd]
    assert ahead[0].cost == pytest.approx(0.6 * router.edge_time[fwd])
    _assert_valid(router, ahead)


def test_alternatives_never_reintroduce_the_backwards_shortcut(engine):
    g, _, router = engine
    fwd, rev = _edge(g, "AB", True), _edge(g, "AB", False)
    # Wide-open alternative settings so every candidate that could be offered is considered.
    paths = router.search(_snap((fwd, 0.8), (rev, 0.2)), _snap((fwd, 0.2), (rev, 0.8)), None, traffic=False,
                          alternatives=5, max_stretch=50.0, max_share=1.0)
    assert paths[0].edges == [rev]
    assert not any(p.edges == [fwd] for p in paths)
    _assert_valid(router, paths)
    # And in the opposite orientation, from every edge both ends can use.
    paths = router.search(_snap((fwd, 0.2), (rev, 0.8)), _snap((fwd, 0.8), (rev, 0.2)), None, traffic=False,
                          alternatives=5, max_stretch=50.0, max_share=1.0)
    assert not any(p.edges == [rev] for p in paths)
    _assert_valid(router, paths)


def test_matching_override_weights_also_avoid_the_shortcut(engine):
    g, _, router = engine
    fwd, rev = _edge(g, "AB", True), _edge(g, "AB", False)
    router._weights(None, False)
    w = router.edge_time.copy()
    (best,) = router.search(_snap((fwd, 0.8), (rev, 0.2)), _snap((fwd, 0.2), (rev, 0.8)), None, alternatives=0,
                            override=(w, router.turn_route * 0.01 + w[router.t_out]))
    assert best.edges == [rev] and best.cost == pytest.approx(0.6 * w[rev])


def test_one_way_dead_end_has_no_route_when_destination_is_behind(tmp_path):
    P = {"A": (0, 0), "B": (S, 0), "C": (2 * S, 0)}
    g = _graph(tmp_path, [
        seg("AB", [P["A"], P["B"]], [("A", 0), ("B", 1)]),
        seg("BC", [P["B"], P["C"]], [("B", 0), ("C", 1)], access=ONE_WAY),  # one-way into a dead end
    ])
    router = Router(g, CostModel(g, Params()))
    bc = _edge(g, "BC")
    with pytest.raises(ValueError, match="no route found"):
        router.search(_snap((bc, 0.8)), _snap((bc, 0.2)), None, traffic=False)
    with pytest.raises(ValueError, match="no route found"):
        router.search(_snap((bc, 0.8)), _snap((bc, 0.2)), None, traffic=False, alternatives=0)
    # the same trip in the legal direction still works
    (ok,) = router.search(_snap((bc, 0.2)), _snap((bc, 0.8)), None, traffic=False, alternatives=0)
    assert ok.edges == [bc] and ok.cost == pytest.approx(0.6 * router.edge_time[bc])


@pytest.fixture()
def loop(tmp_path):
    P = {"P": (0, 0), "Q": (S, 0), "R": (S / 2, S)}
    g = _graph(tmp_path, [
        seg("PQ", [P["P"], P["Q"]], [("P", 0), ("Q", 1)], access=ONE_WAY),
        seg("QR", [P["Q"], P["R"]], [("Q", 0), ("R", 1)], access=ONE_WAY),
        seg("RP", [P["R"], P["P"]], [("R", 0), ("P", 1)], access=ONE_WAY),
    ])
    return g, Router(g, CostModel(g, Params()))


def test_one_way_loop_returns_through_the_starting_edge(loop):
    g, router = loop
    pq_, qr, rp = _edge(g, "PQ"), _edge(g, "QR"), _edge(g, "RP")
    paths = router.search(_snap((pq_, 0.8)), _snap((pq_, 0.2)), None, traffic=False)
    best = paths[0]
    assert best.edges == [pq_, qr, rp, pq_]  # all the way round, re-entering the starting edge
    assert (best.start_frac, best.end_frac) == (0.8, 0.2)
    t = router.edge_time
    turns = router.model.turn_costs(np.array([pq_, qr, rp]), np.array([qr, rp, pq_]), routing=True).sum()
    assert best.cost == pytest.approx(0.2 * t[pq_] + t[qr] + t[rp] + 0.2 * t[pq_] + turns)
    assert best.cost > t[qr] + t[rp]  # longer than the (illegal) direct backwards hop
    _assert_valid(router, paths)
    assert not any(p.edges == [pq_] for p in paths)

    (direct,) = router.search(_snap((pq_, 0.2)), _snap((pq_, 0.8)), None, traffic=False, alternatives=0)
    assert direct.edges == [pq_]
    assert direct.cost == pytest.approx(0.6 * t[pq_])


def test_loop_route_from_a_neighbouring_edge_into_the_start_edge(loop):
    """The start edge's real node stays reachable: another origin edge can still drive into it."""
    g, router = loop
    pq_, qr, rp = _edge(g, "PQ"), _edge(g, "QR"), _edge(g, "RP")
    paths = router.search(_snap((rp, 0.5), (pq_, 0.8)), _snap((pq_, 0.2)), None, traffic=False, alternatives=0)
    assert paths[0].edges == [rp, pq_] and (paths[0].start_frac, paths[0].end_frac) == (0.5, 0.2)
    _assert_valid(router, paths)
