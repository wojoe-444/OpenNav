"""Reachable road geometry with elapsed seconds (opennav.engine.reachability): offline, synthetic graph only.

Parity is checked against the real router: the elapsed seconds the reachability search stamps on a road
point equal `Router.search`'s cost to (outbound) or from (inbound) that point.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import numpy as np
import pytest

from opennav.engine.profile import CostModel, Params
from opennav.engine.reachability import reachable_edges
from opennav.engine.search import Router

from test_engine import S, network

EST = timezone(timedelta(hours=-5))
PEAK = datetime(2026, 11, 18, 8, 15, tzinfo=EST)  # Wednesday AM peak
BIG = 1e6

# Points in the middle of road pieces of the six-node network (never at an intersection, where several
# roads meet and "the" road point is ambiguous). lat = y, lon = x.
MID = {
    "AB": (S, 0.005), "BC": (S, 0.015), "DE": (0.0, 0.005), "EF": (0.0, 0.015),
    "AD": (0.005, 0.0), "BE": (0.005, S), "CF_top": (0.008, 2 * S), "CF_mid": (0.005, 2 * S),
    "CF_low": (0.002, 2 * S),
}


@pytest.fixture()
def traffic(monkeypatch):
    """Time- and edge-dependent congestion, so a search run with the wrong weights would show."""
    def factor(self, when):
        scale = 1.0 + 0.5 * (when.hour % 12) / 12.0
        return scale * (1.0 + 0.15 * (np.arange(self.g.n_edges) % 7))
    monkeypatch.setattr(CostModel, "traffic_factor", factor)


def make_engine(tmp_path, banned=()):
    g = network(tmp_path)
    g.banned = set(banned(g)) if callable(banned) else set(banned)
    model = CostModel(g, Params())
    return SimpleNamespace(graph=g, model=model, router=Router(g, model))


@pytest.fixture()
def eng(tmp_path, traffic):
    return make_engine(tmp_path)


def edge_of(g, seg_id, forward=True):
    (e,) = [e for e in range(g.n_edges) if g.seg_ids[g.seg_idx[e]] == seg_id and bool(g.forward[e]) == forward]
    return e


def rows_of(it) -> np.ndarray:
    chunks = list(it)
    assert all(c.ndim == 2 and c.shape[1] == 6 and c.dtype == np.float64 for c in chunks)
    return np.vstack(chunks) if chunks else np.zeros((0, 6))


def times_at(eng, rows: np.ndarray, point: tuple[float, float], tol_m: float = 0.05) -> list[float]:
    """Elapsed seconds of every emitted segment that passes through `point` (interpolated)."""
    ky, kx = eng.router._k
    q = np.array([point[0] * ky, point[1] * kx])
    a = np.c_[rows[:, 0] * ky, rows[:, 1] * kx]
    b = np.c_[rows[:, 3] * ky, rows[:, 4] * kx]
    ab = b - a
    L2 = np.maximum((ab ** 2).sum(1), 1e-12)
    u = np.clip(((q - a) * ab).sum(1) / L2, 0, 1)
    d = np.hypot(*(a + ab * u[:, None] - q).T)
    hit = d <= tol_m
    return list(rows[hit, 2] + u[hit] * (rows[hit, 5] - rows[hit, 2]))


def snapped(eng, p):
    s = eng.router.snap(*p)
    return (s.lat, s.lon)


def router_cost(eng, a, b, when=PEAK, traffic=True):
    (path,) = eng.router.search(eng.router.snap(*a), eng.router.snap(*b), when, traffic=traffic, alternatives=0)
    return path.cost


# ---- structure of the output
def test_rows_are_oriented_in_increasing_time_and_chunked_consistently(eng):
    o = MID["AD"]
    rows = rows_of(reachable_edges(eng, o, PEAK, BIG))
    assert len(rows) > 0
    assert np.all(rows[:, 5] >= rows[:, 2])
    assert np.all(np.isfinite(rows))
    for size in (1, 3, 1000):
        chunks = list(reachable_edges(eng, o, PEAK, BIG, chunk_traversals=size))
        assert all(len(c) for c in chunks)
        assert np.array_equal(np.vstack(chunks), rows)
    assert len(list(reachable_edges(eng, o, PEAK, BIG, chunk_traversals=1))) > 1


def bent_engine(tmp_path):
    """A -- B -- C where A-B has two bends (4 vertices): polyline pieces must chain with continuous time."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    from opennav.engine.graph import build_graph
    from test_engine import seg

    A, B, C = (0, 0), (0.01, 0.002), (0.02, 0.002)
    rows = [seg("AB", [A, (0.003, 0.0), (0.006, 0.002), B], [("A", 0), ("B", 1)], cls="primary", name="Bend Rd"),
            seg("BC", [B, C], [("B", 0), ("C", 1)], cls="primary", name="Bend Rd")]
    path = tmp_path / "bent.parquet"
    pq.write_table(pa.Table.from_pylist(rows), path)
    g = build_graph(path, log=lambda *_: None)
    model = CostModel(g, Params())
    return SimpleNamespace(graph=g, model=model, router=Router(g, model))


@pytest.mark.parametrize("direction", ["outbound", "inbound"])
def test_rows_chain_into_continuous_polylines_with_proportional_time(tmp_path, traffic, direction):
    eng = bent_engine(tmp_path)
    rows = rows_of(reachable_edges(eng, (0.0005, 0.0), PEAK, BIG, direction=direction))
    ky, kx = eng.router._k
    metres = np.hypot((rows[:, 3] - rows[:, 0]) * ky, (rows[:, 4] - rows[:, 1]) * kx)
    dt = rows[:, 5] - rows[:, 2]
    assert np.all(dt > 0) and np.all(metres > 0)
    touching = np.all(np.isclose(rows[:-1, 3:5], rows[1:, 0:2], atol=1e-12), axis=1)
    # where one row ends at the next row's start, time never runs backwards (a turn delay may add a jump)
    assert np.all(rows[1:, 2][touching] >= rows[:-1, 5][touching] - 1e-9)
    joined = touching & np.isclose(rows[:-1, 5], rows[1:, 2], atol=1e-9)
    # split into runs of rows that continue each other in space and time: the pieces of one polyline
    pace = dt / metres  # constant speed along a directed edge: seconds per metre is equal on all its pieces
    same_edge = joined & np.isclose(pace[:-1], pace[1:], rtol=1e-9)
    assert same_edge.sum() >= 2  # the bent A-B edge comes out as three chained pieces
    assert np.any(same_edge[:-1] & same_edge[1:])


# ---- parity with Router.search
@pytest.mark.parametrize("traffic_on", [True, False])
@pytest.mark.parametrize("origin", list(MID))
def test_outbound_seconds_equal_router_cost_to_every_point(eng, origin, traffic_on):
    rows = rows_of(reachable_edges(eng, MID[origin], PEAK, BIG, traffic=traffic_on))
    for name, p in MID.items():
        point = snapped(eng, p)
        got = times_at(eng, rows, point)
        assert got, f"{name} not reached from {origin}"
        want = router_cost(eng, MID[origin], p, traffic=traffic_on)
        assert min(got) == pytest.approx(want, abs=1e-4), (origin, name)


@pytest.mark.parametrize("traffic_on", [True, False])
@pytest.mark.parametrize("origin", list(MID))
def test_inbound_seconds_equal_router_cost_from_every_point(eng, origin, traffic_on):
    rows = rows_of(reachable_edges(eng, MID[origin], PEAK, BIG, direction="inbound", traffic=traffic_on))
    for name, p in MID.items():
        point = snapped(eng, p)
        got = times_at(eng, rows, point)
        assert got, f"{name} cannot reach {origin}"
        want = router_cost(eng, p, MID[origin], traffic=traffic_on)
        assert min(got) == pytest.approx(want, abs=1e-4), (origin, name)


def test_off_road_origin_uses_the_snapped_point(eng):
    off = (0.0042, 0.0003)  # beside First Avenue
    a = rows_of(reachable_edges(eng, off, PEAK, BIG))
    s = eng.router.snap(*off)
    b = rows_of(reachable_edges(eng, (s.lat, s.lon), PEAK, BIG))
    assert np.allclose(a, b)


def test_every_directed_edge_is_covered_when_the_budget_is_large(eng):
    g = eng.graph
    rows = rows_of(reachable_edges(eng, MID["AB"], PEAK, BIG))
    mids = np.array([g.geom[g.geom_off[e]:g.geom_off[e + 1]].mean(axis=0) for e in range(g.n_edges)])
    for e, m in enumerate(mids):  # the midpoint of every directed edge lies on some emitted segment
        assert times_at(eng, rows, tuple(m)), f"edge {e} missing"


# ---- partial snaps, one-way roads and loop re-entry
def test_loop_reentry_reaches_the_part_of_a_one_way_edge_behind_the_origin(eng):
    g = eng.graph
    cf = edge_of(g, "CF")
    o = MID["CF_mid"]
    rows = rows_of(reachable_edges(eng, o, PEAK, BIG))
    ahead, behind = snapped(eng, MID["CF_low"]), snapped(eng, MID["CF_top"])
    t_ahead, t_behind = times_at(eng, rows, ahead), times_at(eng, rows, behind)
    assert len(t_ahead) == 1  # reached directly only: the loop traversal is clipped to the part behind
    assert len(t_behind) == 1
    # the one-way edge runs C (lat S) -> F (lat 0): "behind" is only reachable by going all the way around
    assert t_behind[0] > t_ahead[0] + 100
    assert t_behind[0] == pytest.approx(router_cost(eng, o, MID["CF_top"]), abs=1e-4)
    assert t_ahead[0] == pytest.approx(router_cost(eng, o, MID["CF_low"]), abs=1e-4)
    # outbound rows on the one-way edge follow travel direction (lat decreasing)
    on_cf = rows[(np.abs(rows[:, 1] - 2 * S) < 1e-9) & (np.abs(rows[:, 4] - 2 * S) < 1e-9)]
    assert len(on_cf) and np.all(on_cf[:, 0] > on_cf[:, 3])
    assert cf >= 0


def test_inbound_orientation_runs_against_travel_and_loops_back_around(eng):
    o = MID["CF_mid"]
    rows = rows_of(reachable_edges(eng, o, PEAK, BIG, direction="inbound"))
    on_cf = rows[(np.abs(rows[:, 1] - 2 * S) < 1e-9) & (np.abs(rows[:, 4] - 2 * S) < 1e-9)]
    assert len(on_cf) and np.all(on_cf[:, 0] < on_cf[:, 3])  # drawn from F up to C: against travel
    top, low = snapped(eng, MID["CF_top"]), snapped(eng, MID["CF_low"])
    t_top, t_low = times_at(eng, rows, top), times_at(eng, rows, low)
    assert len(t_top) == 1 and len(t_low) == 1  # direct part and loop part never overlap
    assert t_top[0] < t_low[0]  # above the origin drives straight down to it; below must go around
    assert t_low[0] == pytest.approx(router_cost(eng, MID["CF_low"], o), abs=1e-4)


def test_partial_snap_fraction_cuts_the_origin_edges(eng):
    g, r = eng.graph, eng.router
    o = (0.0, 0.0025)  # a quarter of the way along Main Street D->E
    s = r.snap(*o)
    rows = rows_of(reachable_edges(eng, o, PEAK, BIG))
    for e, f in s.edges:
        te = r.model.edge_times(PEAK, traffic=True)[e]
        # the ahead part starts at the origin at t = 0 and runs (1 - f) * edge_time seconds to the edge end
        end = g.geom[g.geom_off[e + 1] - 1]
        hit = np.all(np.isclose(rows[:, 3:5], end), axis=1) & (rows[:, 2] < 1e-9 + (1 - f) * te)
        assert hit.any()
        assert rows[hit, 5].min() == pytest.approx((1 - f) * te, rel=1e-9)
        assert rows[:, 2].min() == pytest.approx(0.0, abs=1e-9)


# ---- cutoff
@pytest.mark.parametrize("direction", ["outbound", "inbound"])
def test_cutoff_is_exact_and_matches_the_unbounded_search(eng, direction):
    o = MID["AD"]
    full = rows_of(reachable_edges(eng, o, PEAK, BIG, direction=direction))
    limit = float(np.median(full[:, 5]))
    cut = rows_of(reachable_edges(eng, o, PEAK, limit, direction=direction))
    assert 0 < len(cut) < len(full)
    assert cut[:, 5].max() == pytest.approx(limit, abs=1e-6)  # roads are cut where the budget runs out
    assert cut[:, 2:3].max() <= limit and np.all(cut[:, 5] <= limit + 1e-9)
    for name, p in MID.items():
        point = snapped(eng, p)
        f, c = times_at(eng, full, point), times_at(eng, cut, point)
        if f and min(f) < limit - 1e-6:
            assert min(c) == pytest.approx(min(f), abs=1e-6)
        elif f and min(f) > limit + 1e-6:
            assert not c


def test_tiny_budget_returns_only_the_origin_edges(eng):
    rows = rows_of(reachable_edges(eng, MID["AB"], PEAK, 1.0))
    assert len(rows) and rows[:, 5].max() <= 1.0 + 1e-9
    assert rows[:, 0:2].max() <= S + 1e-4  # nothing leaves the snapped road


# ---- restrictions
def test_turn_restrictions_are_honoured_both_ways(tmp_path, traffic):
    (tmp_path / "plain").mkdir()
    (tmp_path / "ban").mkdir()
    plain = make_engine(tmp_path / "plain")
    banned = make_engine(tmp_path / "ban", banned=lambda g: {(edge_of(g, "DE"), edge_of(g, "EF"))})
    pairs = lambda e: set(zip(e.router.t_in.tolist(), e.router.t_out.tolist()))  # noqa: E731
    assert (edge_of(plain.graph, "DE"), edge_of(plain.graph, "EF")) in pairs(plain)
    assert (edge_of(banned.graph, "DE"), edge_of(banned.graph, "EF")) not in pairs(banned)
    a, b = MID["DE"], MID["EF"]  # the trip a -> b drives straight on from Main Street DE into EF
    for direction, origin, point in (("outbound", a, b), ("inbound", b, a)):
        times = {}
        for name, e in (("plain", plain), ("banned", banned)):
            rows = rows_of(reachable_edges(e, origin, PEAK, BIG, direction=direction))
            times[name] = min(times_at(e, rows, snapped(e, point)))
            assert times[name] == pytest.approx(router_cost(e, a, b), abs=1e-4)
        assert times["banned"] > times["plain"] + 1.0  # the banned straight-ahead move forces a detour


def test_restricted_roads_cost_what_the_router_charges(eng):
    # Gate Road (BE) is destination-only: entering it adds the routing penalty, exactly as in Router.search
    rows = rows_of(reachable_edges(eng, MID["AD"], PEAK, BIG))
    t = min(times_at(eng, rows, snapped(eng, MID["BE"])))
    assert t == pytest.approx(router_cost(eng, MID["AD"], MID["BE"]), abs=1e-4)


# ---- traffic and departure
def test_traffic_flag_and_departure_snapshot(eng):
    o, p = MID["AD"], snapped(eng, MID["EF"])

    def best(**kw):
        return min(times_at(eng, rows_of(reachable_edges(eng, o, kw.pop("when", PEAK), BIG, **kw)), p))

    free = best(traffic=False)
    assert free == pytest.approx(router_cost(eng, o, MID["EF"], traffic=False), abs=1e-4)
    assert best(traffic=True) != pytest.approx(free)
    # the model reads only local weekday and clock minute: other seconds / same weekday a week later agree
    assert best(when=PEAK.replace(second=41, microsecond=5)) == pytest.approx(best())
    assert best(when=PEAK + timedelta(days=7)) == pytest.approx(best())
    # another clock time reads different weights, and each matches the router at that time
    later = PEAK.replace(hour=15)
    assert best(when=later) != pytest.approx(best())
    assert best(when=later) == pytest.approx(router_cost(eng, o, MID["EF"], when=later), abs=1e-4)
    # traffic=False ignores the departure entirely
    assert best(traffic=False, when=later) == pytest.approx(free)


def test_no_state_is_left_on_the_router_model_or_graph(eng):
    r, g = eng.router, eng.graph
    free, tin, tout, turn = r.model.free_time.copy(), r.t_in.copy(), r.t_out.copy(), r.turn_route.copy()
    geom = g.geom.copy()
    rows_of(reachable_edges(eng, MID["AB"], PEAK, BIG))
    rows_of(reachable_edges(eng, MID["AB"], PEAK, BIG, direction="inbound", traffic=False))
    assert getattr(r, "_cache_key", None) is None and getattr(r, "edge_time", None) is None
    assert np.array_equal(free, r.model.free_time) and np.array_equal(tin, r.t_in)
    assert np.array_equal(tout, r.t_out) and np.array_equal(turn, r.turn_route)
    assert np.array_equal(geom, g.geom)


def test_results_do_not_depend_on_what_the_router_ran_before(eng):
    first = rows_of(reachable_edges(eng, MID["BC"], PEAK, BIG))
    router_cost(eng, MID["AB"], MID["EF"], when=PEAK.replace(hour=3), traffic=False)  # poisons the router cache
    again = rows_of(reachable_edges(eng, MID["BC"], PEAK, BIG))
    assert np.array_equal(first, again)


# ---- input checking happens at call time
def test_bad_input_raises_when_called_not_when_iterated(eng):
    with pytest.raises(ValueError, match="direction"):
        reachable_edges(eng, MID["AB"], PEAK, 100, direction="sideways")
    with pytest.raises(ValueError, match="UTC offset"):
        reachable_edges(eng, MID["AB"], datetime(2026, 11, 18, 8, 15), 100)
    for bad in (0, -5, float("nan"), float("inf"), "soon", None):
        with pytest.raises(ValueError, match="max_seconds"):
            reachable_edges(eng, MID["AB"], PEAK, bad)
    with pytest.raises(ValueError):
        reachable_edges(eng, (float("nan"), 0.0), PEAK, 100)
    with pytest.raises(ValueError):
        reachable_edges(eng, MID["AB"], PEAK, 100, chunk_traversals=0)

    def no_road(lat, lon, *a, **k):
        raise ValueError(f"no drivable road near {lat},{lon}")
    eng.router.snap = no_road
    with pytest.raises(ValueError, match="no drivable road"):
        reachable_edges(eng, (10.0, 10.0), PEAK, 100)
