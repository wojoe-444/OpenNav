"""Traffic weights must depend only on the departure the model reads, not on request order.

Synthetic graph from test_engine, temp dirs only: no network, no region data, no provider calls.
"""
from __future__ import annotations

from datetime import datetime, timedelta

import numpy as np
import pytest

from opennav.engine.profile import CostModel, Params
from opennav.engine.search import Router
from opennav.models import RouteRequest
from opennav.providers.opennav_local import OpenNavProvider
from test_engine import S, network

# 2024-01-08 is a Monday, 2024-01-13 a Saturday (local wall clock, as the model reads it).
MON_0801 = datetime(2024, 1, 8, 8, 1)
MON_0814 = datetime(2024, 1, 8, 8, 14)
MON_0800 = datetime(2024, 1, 8, 8, 0)
SAT_0800 = datetime(2024, 1, 13, 8, 0)

ORIGIN = (S * 0.5, 0.0001)
DEST = (0.0002, 2 * S - 0.0005)


@pytest.fixture()
def graph(tmp_path):
    return network(tmp_path)


def fresh_router(g) -> Router:
    return Router(g, CostModel(g, Params()))


def fresh_weights(g, when, traffic=True) -> np.ndarray:
    return fresh_router(g)._weights(when, traffic).copy()


def test_minutes_inside_one_quarter_hour_are_not_collapsed(graph):
    a, b = fresh_weights(graph, MON_0801), fresh_weights(graph, MON_0814)
    assert not np.allclose(a, b)  # the model really does see 08:01 and 08:14 differently


@pytest.mark.parametrize("order", [(MON_0801, MON_0814), (MON_0814, MON_0801)])
def test_weights_match_fresh_routers_in_either_request_order(graph, order):
    shared = fresh_router(graph)
    for when in order:
        np.testing.assert_array_equal(shared._weights(when, True), fresh_weights(graph, when))
        np.testing.assert_array_equal(shared.edge_time, fresh_router(graph).model.edge_times(when))


def test_same_minute_on_a_different_weekday_is_recomputed(graph):
    shared = fresh_router(graph)
    shared._weights(MON_0800, True)
    np.testing.assert_array_equal(shared._weights(SAT_0800, True), fresh_weights(graph, SAT_0800))
    assert not np.allclose(fresh_weights(graph, MON_0800), fresh_weights(graph, SAT_0800))


def test_seconds_and_date_do_not_matter_only_weekday_and_minute(graph):
    shared = fresh_router(graph)
    first = shared._weights(MON_0800, True)
    key = shared._cache_key
    again = shared._weights(MON_0800.replace(second=59, microsecond=5), True)
    assert again is first and shared._cache_key == key
    next_week = shared._weights(MON_0800 + timedelta(days=7), True)
    assert next_week is first  # same weekday and minute: identical model input


def test_traffic_off_is_free_flow_and_ignores_time(graph):
    shared = fresh_router(graph)
    shared._weights(MON_0800, True)  # warm the cache with a congested set
    free = fresh_router(graph)
    expected = free.turn_route + free.model.free_time[free.t_out]
    for when in (MON_0800, SAT_0800, None):
        np.testing.assert_allclose(shared._weights(when, False), expected)
        np.testing.assert_array_equal(shared.edge_time, shared.model.free_time)
    # and switching traffic back on does not reuse the free-flow set
    np.testing.assert_array_equal(shared._weights(MON_0800, True), fresh_weights(graph, MON_0800))


def test_override_invalidates_the_cache(graph):
    shared = fresh_router(graph)
    shared._weights(MON_0800, True)
    s, t = shared.snap(*ORIGIN), shared.snap(*DEST)
    free = shared.model.free_time
    shared.search(s, t, MON_0800, traffic=True, alternatives=0,
                  override=(free * 3.0, shared.turn_route + (free * 3.0)[shared.t_out]))
    # same departure as before the override: must be rebuilt, not served from the stale key
    np.testing.assert_array_equal(shared._weights(MON_0800, True), fresh_weights(graph, MON_0800))
    np.testing.assert_array_equal(shared.edge_time, fresh_router(graph).model.edge_times(MON_0800))


# ---- provider: "now" is resolved once per route


class FakeClock:
    def __init__(self, now: datetime):
        self.now = now
        self.calls = 0

    def __call__(self) -> datetime:
        self.calls += 1
        return self.now


class Eng:
    def __init__(self, g, model, router):
        self.graph, self.model, self.router = g, model, router


def make_engine(g) -> Eng:
    model = CostModel(g, Params())
    return Eng(g, model, Router(g, model))


def route(provider, eng, departure=None):
    return provider.route_points(eng, RouteRequest("x", "y", departure=departure), ORIGIN, DEST)


def summary(res):
    r = res.best
    return r.duration_s, r.static_duration_s, [(c.level, c.distance_m) for c in r.congestion]


def test_now_is_resolved_once_and_shared_by_routing_and_congestion(graph):
    eng = make_engine(graph)
    clock = FakeClock(MON_0800)
    seen = []
    real_search, real_factor = eng.router.search, eng.model.traffic_factor
    eng.router.search = lambda s, t, when, **kw: (seen.append(("search", when)), real_search(s, t, when, **kw))[1]
    eng.model.traffic_factor = lambda when: (seen.append(("factor", when)), real_factor(when))[1]
    res = route(OpenNavProvider(clock=clock), eng)
    assert clock.calls == 1
    assert [k for k, _ in seen if k == "search"] == ["search"]
    assert {when for _, when in seen} == {MON_0800}  # routing, edge times and congestion agree
    assert seen[-1][0] == "factor"
    assert res.request.departure is None  # the public request is untouched


def test_explicit_departure_never_reads_the_clock(graph):
    clock = FakeClock(SAT_0800)
    route(OpenNavProvider(clock=clock), make_engine(graph), MON_0800)
    assert clock.calls == 0


def test_advancing_the_clock_between_now_requests_changes_the_route_times(graph):
    eng = make_engine(graph)
    clock = FakeClock(datetime(2024, 1, 8, 3, 0))
    provider = OpenNavProvider(clock=clock)
    night = summary(route(provider, eng))
    clock.now = MON_0800
    morning = summary(route(provider, eng))
    assert morning[0] > night[0]
    assert night == summary(route(OpenNavProvider(clock=FakeClock(datetime(2024, 1, 8, 3, 0))), make_engine(graph)))
    assert morning == summary(route(OpenNavProvider(clock=FakeClock(MON_0800)), make_engine(graph)))
    # and going back reproduces the first answer exactly
    clock.now = datetime(2024, 1, 8, 3, 0)
    assert summary(route(provider, eng)) == night


@pytest.mark.parametrize("order", [(MON_0801, MON_0814), (MON_0814, MON_0801)])
def test_provider_results_match_fresh_engines_in_either_order(graph, order):
    shared = make_engine(graph)
    provider = OpenNavProvider()
    for when in order:
        assert summary(route(provider, shared, when)) == summary(route(provider, make_engine(graph), when))


def test_traffic_model_off_stays_free_flow_at_any_clock(graph):
    clock = FakeClock(MON_0800)
    provider = OpenNavProvider(traffic_model=False, clock=clock)
    eng = make_engine(graph)
    first = route(provider, eng)
    clock.now = SAT_0800
    second = route(provider, eng)
    assert first.best.duration_s == pytest.approx(first.best.static_duration_s)
    assert summary(first) == summary(second)
    assert first.best.congestion == []
