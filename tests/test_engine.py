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
from opennav.scoring import coverage, format_score, match_routes, norm_road, score, summary_score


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


# --- one-to-one alternate matching -------------------------------------------------

def _north(n=50, lon=-84.0):
    return [(33.0 + i * 0.001, lon) for i in range(n)]


def _east(n=50, lat=33.0):
    return [(lat, -84.0 + i * 0.001) for i in range(n)]


def _result(provider, *routes):
    return RouteResult(RouteRequest("o", "d"), provider, list(routes))


def test_match_routes_beats_greedy():
    # Greedy (by best pair, or per-row argmax) hands o0 to t0 and strands t1;
    # the maximum-total assignment is t0->o1, t1->o0.
    ov = np.array([[0.90, 0.80],
                   [0.85, 0.10]])
    assert match_routes(ov) == {0: 1, 1: 0}


def test_match_routes_threshold_and_unmatched_rows():
    ov = np.array([[0.49, 0.20],
                   [0.50, 0.30],
                   [0.10, 0.10]])
    assert match_routes(ov) == {1: 0}  # 0.50 is eligible, 0.49 is not
    assert match_routes(np.zeros((2, 0))) == {}
    assert match_routes(np.zeros((0, 2))) == {}


def test_match_routes_exact_ties_are_deterministic():
    ov = np.ones((2, 2))
    assert match_routes(ov) == {0: 0, 1: 1}
    assert match_routes(np.ones((2, 1))) == {0: 0}  # one route, two identical rows: lower index wins
    assert match_routes(np.ones((1, 2))) == {0: 0}
    assert match_routes(np.ones((3, 3))) == {0: 0, 1: 1, 2: 2}


def test_two_official_routes_one_modeled_route_gets_credit_once():
    a = _north()
    truth = _result("google", _route(a, 30, "I-285 W"), _route(list(a), 33, "I-285 W alt"))
    ours = _result("opennav", _route(a, 30, "I-285 W"))
    s = score(ours, truth)
    assert [x.ours_index for x in s.matches] == [0, None]
    assert s.matches[0].overlap == pytest.approx(1.0)
    assert s.matches[1].overlap == 0.0 and s.matches[1].duration_err is None
    assert s.matches[1].ours_summary is None
    # diagnostics keep the best overlap even though the route was already claimed
    assert s.matches[1].best_overlap == pytest.approx(1.0) and s.matches[1].best_index == 0
    assert s.metrics["alternates"] == pytest.approx(0.5)
    assert "not found (best overlap 100%)" in format_score("x", s)


def test_missing_alternate_is_not_covered_by_the_best_route():
    # The old independent argmax gave this a perfect alternates score.
    a, b = _north(), _east()
    truth = _result("google", _route(a, 30, "I-285 W"), _route(b, 33, "I-75 S"))
    s = score(_result("opennav", _route(a, 30, "I-285 W")), truth)
    assert s.metrics["alternates"] == pytest.approx(0.5)
    assert s.matches[1].ours_index is None


def test_identical_distinct_routes_keep_full_credit():
    a, b = _north(), _east()
    truth = _result("google", _route(a, 30, "I-285 W"), _route(b, 33, "I-75 S"), _route(list(a), 35, "I-285 W"))
    ours = _result("opennav", _route(a, 30, "I-285 W"), _route(b, 33, "I-75 S"), _route(list(a), 35, "I-285 W"))
    s = score(ours, truth)
    assert [x.ours_index for x in s.matches] == [0, 1, 2]
    assert s.metrics["alternates"] == pytest.approx(1.0)
    assert s.metrics["ranking"] == pytest.approx(1.0)


def test_swapped_rankings_use_the_unique_matches():
    a, b = _north(), _east()
    truth = _result("google", _route(a, 30, "A"), _route(b, 33, "B"))
    s = score(_result("opennav", _route(b, 30, "B"), _route(a, 33, "A")), truth)
    assert [x.ours_index for x in s.matches] == [1, 0]
    assert s.metrics["alternates"] == pytest.approx(1.0)
    assert s.metrics["ranking"] == 0.0  # best not first, matched order fully inverted


def test_all_below_threshold_means_no_credit_but_diagnostics():
    a, b = _north(), _east()
    short = _north(15)  # covers ~30 % of a: overlap (F1) ~0.46, under the 0.5 threshold
    truth = _result("google", _route(a, 30, "A"), _route(b, 33, "B"))
    s = score(_result("opennav", _route(short, 30, "S"), _route(_east(50, lat=34.0), 33, "X")), truth)
    assert all(x.ours_index is None and x.overlap == 0.0 for x in s.matches)
    assert s.matches[0].best_index == 0 and 0.4 < s.matches[0].best_overlap < 0.5
    assert s.metrics["alternates"] == 0.0
    assert s.metrics["ranking"] == pytest.approx(0.3)  # no best match; no pairs to disagree
    assert set(s.to_dict()["matches"][0]) >= {"truth_index", "ours_index", "overlap", "duration_err",
                                              "truth_summary", "ours_summary"}


def test_exact_tie_prefers_lower_truth_index():
    a = _north()
    truth = _result("google", _route(a, 30, "A"), _route(list(a), 31, "A2"))
    s = score(_result("opennav", _route(a, 30, "A")), truth)
    assert [x.ours_index for x in s.matches] == [0, None]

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

# ---- route geometry is clipped at the snapped endpoints

def _zigzag(x0, y0, n, dx, dy):
    """n equal-length segments alternating up/down: vertex k sits exactly at fraction k/n."""
    return [(x0 + k * dx, y0 + (dy if k % 2 else 0.0)) for k in range(n + 1)]


def _lerp(coords, frac):
    """(lat, lon) at a length fraction of an equal-segment (lon, lat) polyline."""
    n = len(coords) - 1
    i = min(int(frac * n), n - 1)
    u = frac * n - i
    (x0, y0), (x1, y1) = coords[i], coords[i + 1]
    return y0 + u * (y1 - y0), x0 + u * (x1 - x0)


def _chain(tmp_path):
    """A -- curved -- B -- straight -- C -- curved -- D (two-way, residential)."""
    one = _zigzag(0.0, 0.0, 5, 0.002, 0.001)                                  # A..B
    two = [one[-1], (one[-1][0], 0.006)]                                      # B..C, due north
    three = [two[-1]] + [(two[-1][0] + 0.003 * (k + 1), 0.006 + (0.002 if k % 2 == 0 else 0.0)) for k in range(4)]
    rows = [
        seg("ONE", one, [("A", 0), ("B", 1)], name="Curve Road"),
        seg("TWO", two, [("B", 0), ("C", 1)], name="Mid Street"),
        seg("THREE", three, [("C", 0), ("D", 1)], name="End Road"),
    ]
    path = tmp_path / "chain.parquet"
    pq.write_table(pa.Table.from_pylist(rows), path)
    g = build_graph(path, log=lambda *_: None)
    model = CostModel(g, Params())
    return g, model, Router(g, model), one, two, three


def _metres(router, pts):
    xy = np.asarray(pts, dtype=float) * np.asarray(router._k)
    return float(np.hypot(*np.diff(xy, axis=0).T).sum())


def _trip(tmp_path, o, d):
    g, model, router, *shapes = _chain(tmp_path)

    class Eng:
        pass

    eng = Eng()
    eng.graph, eng.model, eng.router = g, model, router
    res = OpenNavProvider(traffic_model=False, alternatives=0).route_points(eng, RouteRequest("x", "y"), o, d)
    return g, router, res.best, shapes


def _has(geom, vertex_lonlat, tol=1e-9):
    lat, lon = vertex_lonlat[1], vertex_lonlat[0]
    return any(abs(a - lat) < tol and abs(b - lon) < tol for a, b in geom)


def test_clip_polyline_keeps_only_inner_vertices():
    from opennav.engine.search import slice_polyline
    geo = np.array([(0.0, 0.0), (1.0, 1.0), (0.0, 2.0), (1.0, 3.0), (0.0, 4.0)])
    out = slice_polyline(geo, 0.125, 0.875, (1.0, 1.0))
    assert out == pytest.approx(np.array([[0.5, 0.5], [1.0, 1.0], [0.0, 2.0], [1.0, 3.0], [0.5, 3.5]]))
    inner = slice_polyline(geo, 0.25, 0.75, (1.0, 1.0))  # ends land exactly on vertices: no duplicates
    assert inner == pytest.approx(np.array([[1.0, 1.0], [0.0, 2.0], [1.0, 3.0]]))
    assert slice_polyline(geo, 0.0, 1.0, (1.0, 1.0)).tolist() == geo.tolist()  # no duplicate ends
    assert slice_polyline(geo, 0.6, 0.4, (1.0, 1.0)).shape == (2, 2)  # degenerate: a point


def test_single_curved_edge_clipped_25_to_75_and_reverse(tmp_path):
    # Paths are built by hand: on a two-way edge the search can currently pick the reversed
    # directed edge for a forward trip (issue #6), which is not what this test is about.
    g, model, router, one, _, _ = _chain(tmp_path)
    start, end = _lerp(one, 0.25), _lerp(one, 0.75)
    s, t = router.snap(*start), router.snap(*end)
    fwd, rev = (next(e for e in range(g.n_edges) if g.seg_ids[g.seg_idx[e]] == "ONE" and g.forward[e] == f)
                for f in (True, False))

    def clipped(e, a, b):
        return router.path_geometry(Path([e], 0.0, dict(a.edges)[e], dict(b.edges)[e]), a, b)

    forward = clipped(fwd, s, t)
    # vertices at 0, .2, .8, 1 lie outside the trip; .4 and .6 lie inside
    for k in (0, 1, 4, 5):
        assert not _has(forward, one[k]), k
    for k in (2, 3):
        assert _has(forward, one[k]), k
    assert len(forward) == 4  # snapped start, two bends, snapped end
    assert forward[0] == pytest.approx(start, abs=1e-7) and forward[-1] == pytest.approx(end, abs=1e-7)
    assert _metres(router, forward) == pytest.approx(0.5 * float(g.length_m[fwd]), rel=0.01)

    backward = clipped(rev, t, s)  # the reverse trip drives the opposite directed edge
    assert np.array(backward) == pytest.approx(np.array(forward[::-1]), abs=1e-7)
    for k in (0, 1, 4, 5):
        assert not _has(backward, one[k]), k
    assert _metres(router, backward) == pytest.approx(0.5 * float(g.length_m[rev]), rel=0.01)


def test_multi_edge_trip_clips_first_and_last_only(tmp_path):
    one = _zigzag(0.0, 0.0, 5, 0.002, 0.001)
    o = _lerp(one, 0.25)
    three = [(0.01, 0.006)] + [(0.01 + 0.003 * (k + 1), 0.006 + (0.002 if k % 2 == 0 else 0.0)) for k in range(4)]
    d = _lerp(three, 0.6)
    g, router, best, (one_, two, three_) = _trip(tmp_path, o, d)
    geom = best.geometry
    assert one_ == one and three_ == three
    # first edge: only the bends after 25%; last edge: only the bends before 60%
    for k in (0, 1):
        assert not _has(geom, one[k]), k
    for k in (2, 3, 4, 5):
        assert _has(geom, one[k]), k
    assert _has(geom, two[1])  # interior edge kept whole, including both junctions
    for k in (0, 1, 2):
        assert _has(geom, three[k]), k
    for k in (3, 4):
        assert not _has(geom, three[k]), k
    assert geom[0] == pytest.approx(o, abs=1e-7) and geom[-1] == pytest.approx(d, abs=1e-7)
    # no repeated joins at B or C
    assert all(a != b for a, b in zip(geom, geom[1:]))
    # drawn length agrees with the traversed length the route reports
    assert _metres(router, geom) == pytest.approx(best.distance_m, rel=0.01)


def test_every_alternative_is_clipped_at_the_snapped_endpoints(engine):
    g, model, router = engine

    class Eng:
        pass

    eng = Eng()
    eng.graph, eng.model, eng.router = g, model, router
    o, d = (0.005, 0.015), (0.0002, 0.0005)  # this trip has two alternatives on the grid
    s, t = router.snap(*o), router.snap(*d)
    res = OpenNavProvider(traffic_model=True, alternatives=2).route_points(eng, RouteRequest(
        "x", "y", departure=datetime(2026, 11, 18, 8, tzinfo=ZoneInfo("America/New_York"))), o, d)
    assert len(res.routes) >= 3
    for r in res.routes:
        assert r.geometry[0] == pytest.approx((s.lat, s.lon), abs=1e-9)
        assert r.geometry[-1] == pytest.approx((t.lat, t.lon), abs=1e-9)
        assert all(a != b for a, b in zip(r.geometry, r.geometry[1:]))
        assert _metres(router, r.geometry) == pytest.approx(r.distance_m, rel=0.02)


# ---- congestion alerts count contiguous, traveled meters only

def _cong(edges, lengths, factors, labels):
    """Run `_congestion` on a synthetic path: edge ids, clipped lengths, one factor per
    edge id, and a road label per traversal (grouped into runs like guidance does)."""
    from types import SimpleNamespace

    from opennav.providers.opennav_local import _congestion
    runs, prev = [], object()
    for i, e in enumerate(edges):
        if not runs or labels[i] != prev:
            runs.append(SimpleNamespace(label=labels[i], edges=[]))
        runs[-1].edges.append(e)
        prev = labels[i]
    return _congestion(edges, np.array(lengths, dtype=float), np.array(factors, dtype=float), runs)


def test_congestion_merges_adjacent_slow_stretches_below_the_minimum():
    out = _cong([0, 1], [250, 250], [1.5, 1.5], ["Main St", "Main St"])
    assert len(out) == 1
    assert (out[0].road, out[0].level, out[0].distance_m) == ("Main St", "SLOW", 500.0)
    # each half alone is under 400 m
    assert _cong([0], [250], [1.5], ["Main St"]) == []


def test_congestion_free_flow_gap_breaks_the_stretch():
    out = _cong([0, 1, 2], [250, 300, 250], [1.5, 1.0, 1.5], ["Main St"] * 3)
    assert out == []  # two 250 m stretches, never merged across the normal-speed edge
    out = _cong([0, 1, 2, 3], [450, 300, 450, 100], [1.5, 1.0, 1.5, 1.5], ["Main St"] * 4)
    assert [c.distance_m for c in out] == [450.0, 550.0]


def test_congestion_severity_or_road_change_does_not_merge():
    out = _cong([0, 1], [250, 250], [1.5, 2.0], ["Main St", "Main St"])
    assert out == []  # SLOW 250 + TRAFFIC_JAM 250: neither reaches 400 m alone
    out = _cong([0, 1], [450, 450], [1.5, 2.0], ["Main St", "Main St"])
    assert [(c.level, c.distance_m) for c in out] == [("SLOW", 450.0), ("TRAFFIC_JAM", 450.0)]
    out = _cong([0, 1], [450, 450], [1.5, 1.5], ["Main St", "Oak Ln"])
    assert [(c.road, c.distance_m) for c in out] == [("Main St", 450.0), ("Oak Ln", 450.0)]


def test_congestion_thresholds_are_unchanged():
    out = _cong([0, 1, 2], [500, 500, 500], [1.29, 1.3, 1.8], ["a", "b", "c"])
    assert [(c.road, c.level) for c in out] == [("b", "SLOW"), ("c", "TRAFFIC_JAM")]


def test_congestion_counts_repeated_edges_per_traversal():
    # edge 0 is driven twice (clipped to 250 m each time) with a free-flow edge between
    out = _cong([0, 1, 0], [250, 300, 250], [1.5, 1.0], ["Main St"] * 3)
    assert out == []
    out = _cong([0, 0], [250, 250], [1.5], ["Main St"] * 2)
    assert [c.distance_m for c in out] == [500.0]


def test_short_trip_on_a_long_slow_edge_raises_no_alert(engine, monkeypatch):
    g, model, router = engine

    class Eng:
        pass

    eng = Eng()
    eng.graph, eng.model, eng.router = g, model, router
    monkeypatch.setattr(model, "traffic_factor", lambda dep: np.full(g.n_edges, 1.5))
    req = RouteRequest("x", "y", departure=datetime(2026, 11, 18, 8, tzinfo=ZoneInfo("America/New_York")))
    prov = OpenNavProvider(traffic_model=True, alternatives=0)
    # the one-way Third Avenue edge (~1.1 km): drive about 100 m of it
    short = prov.route_points(eng, req, (S * 0.75, 2 * S), (S * 0.65, 2 * S)).best
    assert 50 < short.distance_m < 200
    assert short.congestion == []
    # driving about half of it is long enough to report, in traveled meters
    longer = prov.route_points(eng, req, (S * 0.9, 2 * S), (S * 0.4, 2 * S)).best
    assert len(longer.congestion) == 1
    assert longer.congestion[0].distance_m == pytest.approx(longer.distance_m, rel=1e-6)
    cf = [e for e in range(g.n_edges) if g.seg_ids[g.seg_idx[e]] == "CF"][0]
    assert longer.congestion[0].distance_m < 0.6 * float(g.length_m[cf])  # not the whole edge


# ---- step geometry is clipped like route geometry (issue #25)

def _provider_route(g, router, o, d):
    class Eng:
        pass

    eng = Eng()
    eng.graph, eng.model, eng.router = g, router.model, router
    return OpenNavProvider(traffic_model=False, alternatives=0).route_points(eng, RouteRequest("x", "y"), o, d).best


def _assert_steps_follow_route(router, route):
    """Steps tile the driven line exactly: same ends, no overshoot, lengths match their distance."""
    from opennav.engine.search import join_parts
    steps = route.steps
    assert steps[0].geometry[0] == pytest.approx(route.geometry[0], abs=1e-9)
    assert steps[-1].geometry[-1] == pytest.approx(route.geometry[-1], abs=1e-9)
    joined = join_parts([np.array(s.geometry) for s in steps])
    np.testing.assert_allclose(joined, route.geometry, atol=1e-9, rtol=0)
    for s in steps:
        assert _metres(router, s.geometry) == pytest.approx(s.distance_m, rel=0.02)
    assert sum(_metres(router, s.geometry) for s in steps) == pytest.approx(route.distance_m, rel=0.02)


def test_multi_step_trip_clips_first_and_last_step(tmp_path):
    one = _zigzag(0.0, 0.0, 5, 0.002, 0.001)
    three = [(0.01, 0.006)] + [(0.01 + 0.003 * (k + 1), 0.006 + (0.002 if k % 2 == 0 else 0.0)) for k in range(4)]
    g, router, best, _ = _trip(tmp_path, _lerp(one, 0.25), _lerp(three, 0.6))
    assert len(best.steps) == 3
    first, last = best.steps[0], best.steps[-1]
    for k in (0, 1):
        assert not _has(first.geometry, one[k]), k
    assert _has(first.geometry, one[2])
    for k in (3, 4):
        assert not _has(last.geometry, three[k]), k
    assert _has(last.geometry, three[2])
    assert first.distance_m == pytest.approx(0.75 * float(g.length_m[_edge(g, "ONE")]), rel=1e-6)
    _assert_steps_follow_route(router, best)


def test_merged_run_clips_only_its_outer_edges(tmp_path):
    one = _zigzag(0.0, 0.0, 5, 0.002, 0.001)
    two = [one[-1], (0.016, 0.001)]
    three = [two[-1]] + [(0.016 + 0.002 * (k + 1), 0.001 + (0.0005 if k % 2 == 0 else 0.0)) for k in range(3)]
    g = _graph(tmp_path, [
        seg("ONE", one, [("A", 0), ("B", 1)], name="Long Road"),
        seg("TWO", two, [("B", 0), ("C", 1)], name="Long Road"),
        seg("THREE", three, [("C", 0), ("D", 1)], name="Long Road"),
    ])
    router = Router(g, CostModel(g, Params()))
    route = _provider_route(g, router, _lerp(one, 0.25), _lerp(three, 0.6))
    assert len(route.steps) == 1  # three edges folded into one run
    geo = route.steps[0].geometry
    for k in (0, 1):
        assert not _has(geo, one[k]), k
    assert _has(geo, one[2]) and _has(geo, two[0]) and _has(geo, two[1])
    assert _has(geo, three[1]) and not _has(geo, three[2]) and not _has(geo, three[3])
    assert geo == route.geometry
    _assert_steps_follow_route(router, route)


@pytest.mark.parametrize("reverse", [False, True])
def test_single_edge_step_matches_clipped_route(tmp_path, reverse):
    g, model, router, one, _, _ = _chain(tmp_path)
    a, b = _lerp(one, 0.25), _lerp(one, 0.75)
    route = _provider_route(g, router, *((b, a) if reverse else (a, b)))
    assert len(route.steps) == 1
    assert route.steps[0].geometry == route.geometry
    assert len(route.geometry) == 4  # both ends clipped, only the two inner bends kept
    assert route.steps[0].distance_m == pytest.approx(0.5 * float(g.length_m[_edge(g, "ONE", not reverse)]), rel=0.01)
    _assert_steps_follow_route(router, route)


def test_repeated_edge_trip_clips_each_traversal_by_position(loop):
    g, router = loop
    pq_ = _edge(g, "PQ")
    route = _provider_route(g, router, (0.0, 0.8 * S), (0.0, 0.3 * S))
    assert len(route.steps) == 1  # PQ, QR, RP, PQ again, all one unnamed run
    (step,) = route.steps
    snap_s = router.snap(0.0, 0.8 * S)
    snap_t = router.snap(0.0, 0.3 * S)
    assert step.geometry == route.geometry
    assert step.geometry[0] == pytest.approx((snap_s.lat, snap_s.lon), abs=1e-9)
    assert step.geometry[-1] == pytest.approx((snap_t.lat, snap_t.lon), abs=1e-9)
    others = float(g.length_m[_edge(g, "QR")] + g.length_m[_edge(g, "RP")])
    assert _metres(router, step.geometry) == pytest.approx(others + 0.5 * float(g.length_m[pq_]), rel=0.01)
    assert step.distance_m == pytest.approx(route.distance_m, rel=1e-9)
    # per-traversal static time: PQ's clipped first and last passes differ from a whole edge
    assert step.static_duration_s == pytest.approx(route.static_duration_s, rel=1e-9)
    _assert_steps_follow_route(router, route)
