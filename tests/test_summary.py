"""route_summary (#55): distance and ETA agree exactly with the full provider's best route."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import numpy as np
import pytest

from opennav.engine.guidance import Guidance
from opennav.engine.profile import CostModel, Params
from opennav.engine.search import Router
from opennav.engine.summary import SummaryError, route_summary
from opennav.models import RouteRequest
from opennav.providers.base import ProviderError
from opennav.providers.opennav_local import OpenNavProvider

from test_engine import ONE_WAY, S, _edge, _graph, _lerp, _zigzag, network, seg

EST = timezone(timedelta(hours=-5))
MORNING = datetime(2026, 11, 18, 8, 15, tzinfo=EST)    # Wednesday, AM peak
SUNDAY = datetime(2026, 11, 22, 3, 0, tzinfo=EST)


def _engine(g, model, router):
    return SimpleNamespace(graph=g, model=model, router=router)


def _full(eng, o, d, departure):
    """What the full provider reports for the best route (traffic on, no alternatives)."""
    provider = OpenNavProvider(traffic_model=True, alternatives=0)
    req = RouteRequest("x", "y", departure=departure, alternatives=False)
    best = provider.route_points(eng, req, o, d).best
    return best.distance_m, best.duration_s


def _same(eng, o, d, departure=MORNING):
    got = route_summary(eng, o, d, departure)
    want = _full(eng, o, d, departure)
    assert isinstance(got, tuple) and len(got) == 2 and all(type(x) is float for x in got)
    assert got == pytest.approx(want, rel=1e-12)
    return got


@pytest.fixture()
def traffic(monkeypatch):
    """A traffic factor that differs by edge and by time, so weights that are wrong would show."""
    def factor(self, when):
        scale = 1.0 + 0.5 * (when.hour % 12) / 12.0
        return scale * (1.0 + 0.15 * (np.arange(self.g.n_edges) % 7))
    monkeypatch.setattr(CostModel, "traffic_factor", factor)


@pytest.fixture()
def grid(tmp_path):
    g = network(tmp_path)
    model = CostModel(g, Params())
    return _engine(g, model, Router(g, model))


@pytest.fixture()
def loop(tmp_path):
    P = {"P": (0, 0), "Q": (S, 0), "R": (S / 2, S)}
    g = _graph(tmp_path, [
        seg("PQ", [P["P"], P["Q"]], [("P", 0), ("Q", 1)], access=ONE_WAY),
        seg("QR", [P["Q"], P["R"]], [("Q", 0), ("R", 1)], access=ONE_WAY),
        seg("RP", [P["R"], P["P"]], [("R", 0), ("P", 1)], access=ONE_WAY),
    ])
    model = CostModel(g, Params())
    return _engine(g, model, Router(g, model))


@pytest.fixture()
def chain(tmp_path):
    one = _zigzag(0.0, 0.0, 5, 0.002, 0.001)
    two = [one[-1], (one[-1][0], 0.006)]
    three = [two[-1]] + [(two[-1][0] + 0.003 * (k + 1), 0.006 + (0.002 if k % 2 == 0 else 0.0)) for k in range(4)]
    g = _graph(tmp_path, [
        seg("ONE", one, [("A", 0), ("B", 1)], name="Curve Road"),
        seg("TWO", two, [("B", 0), ("C", 1)], name="Mid Street"),
        seg("THREE", three, [("C", 0), ("D", 1)], name="End Road"),
    ])
    model = CostModel(g, Params())
    return _engine(g, model, Router(g, model)), one, two, three


# ---- parity with the full provider

@pytest.mark.parametrize("departure", [MORNING, SUNDAY, datetime(2026, 11, 18, 17, 30, tzinfo=EST)])
def test_grid_trip_matches_full_route(grid, traffic, departure):
    o, d = (0.9 * S, 0.1 * S), (0.1 * S, 1.9 * S)  # (lat, lon)
    dist, dur = _same(grid, o, d, departure)
    assert dist > 0 and dur > 0


def test_traffic_is_applied_and_follows_departure_time(grid, traffic):
    o, d = (0.9 * S, 0.1 * S), (0.1 * S, 1.9 * S)
    morning = route_summary(grid, o, d, MORNING)[1]
    night = route_summary(grid, o, d, MORNING.replace(hour=1))
    assert morning > night[1]
    free = grid.router.search(grid.router.snap(*o), grid.router.snap(*d), None, traffic=False, alternatives=0)[0]
    assert morning > free.cost  # slower than free flow


def test_partial_first_and_last_edges(chain, traffic):
    eng, one, _, three = chain
    o, d = _lerp(one, 0.25), _lerp(three, 0.6)
    dist, _ = _same(eng, o, d)
    g = eng.graph
    first = float(g.length_m[_edge(g, "ONE")])
    mid = float(g.length_m[_edge(g, "TWO")])
    last = float(g.length_m[_edge(g, "THREE")])
    assert dist == pytest.approx(0.75 * first + mid + 0.6 * last, rel=1e-6)


@pytest.mark.parametrize("reverse", [False, True])
def test_partial_single_edge_both_directions(chain, traffic, reverse):
    eng, one, _, _ = chain
    a, b = _lerp(one, 0.25), _lerp(one, 0.75)
    dist, _ = _same(eng, *((b, a) if reverse else (a, b)))
    assert dist == pytest.approx(0.5 * float(eng.graph.length_m[_edge(eng.graph, "ONE")]), rel=0.01)


def test_reversed_trip_is_its_own_route(grid, traffic):
    o, d = (0.9 * S, 0.1 * S), (0.1 * S, 1.9 * S)
    there, back = _same(grid, o, d), _same(grid, d, o)
    assert there != back  # the one-way CF edge makes the two directions differ


def test_repeated_edge_is_driven_and_counted_twice(loop, traffic):
    g = loop.graph
    start, end = (0.0, 0.8 * S), (0.0, 0.3 * S)
    dist, dur = _same(loop, start, end)
    pq_len = float(g.length_m[_edge(g, "PQ")])
    others = float(g.length_m[_edge(g, "QR")] + g.length_m[_edge(g, "RP")])
    assert dist == pytest.approx(others + 0.5 * pq_len, rel=0.01)  # 0.2 + 0.3 of PQ, each pass once
    # driven directly the short way instead, the same two points cost far less
    short_dist, short_dur = _same(loop, end, start)
    assert short_dist == pytest.approx(0.5 * pq_len, rel=0.01)
    assert dist > short_dist and dur > short_dur


def test_same_point_trip(grid, traffic):
    p = (0.1 * S, 0.5 * S)
    dist, dur = _same(grid, p, p)
    assert dist == pytest.approx(0.0, abs=1e-6) and dur >= 0.0


# ---- failures

def test_unreachable_pair_raises_like_the_provider(tmp_path, traffic):
    P = {"A": (0, 0), "B": (S, 0), "C": (2 * S, 0)}
    g = _graph(tmp_path, [
        seg("AB", [P["A"], P["B"]], [("A", 0), ("B", 1)]),
        seg("BC", [P["B"], P["C"]], [("B", 0), ("C", 1)], access=ONE_WAY),  # one-way into a dead end
    ])
    model = CostModel(g, Params())
    eng = _engine(g, model, Router(g, model))
    o, d = (0.0, 1.8 * S), (0.0, 1.2 * S)
    with pytest.raises(SummaryError, match="no route found"):
        route_summary(eng, o, d, MORNING)
    with pytest.raises(ProviderError, match="no route found"):
        _full(eng, o, d, MORNING)
    assert isinstance(SummaryError("x"), ValueError)
    # the legal direction still works
    assert _same(eng, d, o)[0] == pytest.approx(0.6 * float(g.length_m[_edge(g, "BC")]), rel=0.01)


def test_no_drivable_road_nearby_raises(tmp_path):
    g = _graph(tmp_path, [seg("HWY", [(0, 0), (S, 0)], [("A", 0), ("B", 1)], cls="motorway")])
    model = CostModel(g, Params())
    eng = _engine(g, model, Router(g, model))
    with pytest.raises(SummaryError, match="no drivable road"):
        route_summary(eng, (0.0, 0.0), (0.0, S), MORNING)


@pytest.mark.parametrize("bad", [
    (float("nan"), 0.0), (0.0, float("inf")), (91.0, 0.0), (0.0, -181.0), (1.0,), "33,-84", None, ("a", 0.0),
])
@pytest.mark.parametrize("which", ["origin", "destination"])
def test_invalid_coordinates_are_rejected(grid, which, bad):
    good = (0.1 * S, 0.5 * S)
    o, d = (bad, good) if which == "origin" else (good, bad)
    with pytest.raises(SummaryError, match=which):
        route_summary(grid, o, d, MORNING)


@pytest.mark.parametrize("bad", [
    datetime(2026, 11, 18, 8, 15), "2026-11-18T08:15-05:00", None,
])
def test_departure_needs_an_explicit_offset(grid, bad):
    with pytest.raises(SummaryError, match="departure"):
        route_summary(grid, (0.1 * S, 0.5 * S), (0.9 * S, 1.5 * S), bad)


# ---- it is the fast path: one search, no alternates, no route reporting

def test_does_one_search_without_alternates_or_route_building(grid, traffic, monkeypatch):
    calls = []
    real = Router.search

    def spy(self, src, dst, when, traffic=True, alternatives=2, **kw):
        calls.append((when, traffic, alternatives))
        return real(self, src, dst, when, traffic=traffic, alternatives=alternatives, **kw)

    def boom(*a, **k):
        raise AssertionError("route building must not run")

    monkeypatch.setattr(Router, "search", spy)
    monkeypatch.setattr(Router, "path_parts", boom)
    monkeypatch.setattr(Router, "path_geometry", boom)
    monkeypatch.setattr(Router, "path_free_times", boom)
    monkeypatch.setattr(Guidance, "__init__", boom)
    o, d = (0.9 * S, 0.1 * S), (0.1 * S, 1.9 * S)
    got = route_summary(grid, o, d, MORNING)
    assert calls == [(MORNING, True, 0)]
    monkeypatch.undo()
    assert got == pytest.approx(_full(grid, o, d, MORNING), rel=1e-12)


def test_repeated_calls_do_not_change_results(grid, traffic):
    o, d = (0.9 * S, 0.1 * S), (0.1 * S, 1.9 * S)
    first = route_summary(grid, o, d, MORNING)
    route_summary(grid, d, o, SUNDAY)
    assert route_summary(grid, o, d, MORNING) == first
