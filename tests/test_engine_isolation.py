"""Custom cost parameters and dry calibration must not leak into the shared per-region engine.

Everything runs on a three-node synthetic graph built from numpy arrays: no parquet, no
params.json, no network, no region downloads. The L-shaped path A -> B -> C has one turn at B
(a likely signal: two primary roads meet there), so both the per-edge times and the turn array
depend on the parameters.
"""
from __future__ import annotations

from datetime import datetime

import numpy as np
import pytest

import opennav.engine as engine_mod
from opennav import calibrate
from opennav.engine import Engine, params_key
from opennav.engine.graph import PRIMARY, RoadGraph, bearing, haversine
from opennav.engine.profile import PARAMS_PATH, Params
from opennav.engine.search import Router
from opennav.providers.opennav_local import OpenNavProvider

A, B, C = (40.000, -75.000), (40.000, -74.990), (40.010, -74.990)
WHEN = datetime(2024, 1, 8, 8, 0)  # Monday morning peak: the traffic model is active


def tiny_graph() -> RoadGraph:
    nodes: dict[tuple, int] = {}
    src, dst, geoms = [], [], []
    for a, b in ((A, B), (B, C)):
        ia = nodes.setdefault(a, len(nodes))
        ib = nodes.setdefault(b, len(nodes))
        src += [ia, ib]
        dst += [ib, ia]
        geoms += [np.array([a, b]), np.array([b, a])]
    ll = np.array(list(nodes))
    n = len(src)
    geom = np.concatenate(geoms)
    off = np.arange(0, 2 * n + 1, 2)
    start, end = geom[off[:-1]], geom[off[1:] - 1]
    return RoadGraph(
        node_lat=ll[:, 0], node_lon=ll[:, 1], src=np.array(src), dst=np.array(dst),
        length_m=haversine(start[:, 0], start[:, 1], end[:, 0], end[:, 1]),
        cls=np.full(n, PRIMARY, dtype=np.int64), flags=np.zeros(n, dtype=np.int64),
        speed_limit_kph=np.full(n, 80.0), name_idx=np.full(n, -1), ref_idx=np.full(n, -1),
        seg_idx=np.arange(n) // 2, piece_idx=np.zeros(n, dtype=np.int64),
        forward=np.arange(n) % 2 == 0, geom_off=off, geom=geom,
        bearing_start=bearing(start[:, 0], start[:, 1], end[:, 0], end[:, 1]),
        bearing_end=bearing(end[:, 0], end[:, 1], start[:, 0], start[:, 1]),
    )


def slow_params() -> Params:
    p = Params()
    p.time_factor["primary"] = 3.0
    p.signal_delay_s = 400.0
    p.class_weight["primary"] = 0.9
    p.urban_radius_m = 800.0   # also changes the urban/core caches
    return p


@pytest.fixture()
def default_engine(monkeypatch):
    eng = Engine(tiny_graph(), Params())
    monkeypatch.setitem(engine_mod._LOADED, "tiny", eng)
    return eng


def trip_cost(eng: Engine) -> float:
    s = eng.router.snap(A[0], A[1] + 0.0005)
    t = eng.router.snap(C[0] - 0.0005, C[1])
    return eng.router.search(s, t, WHEN, traffic=True, alternatives=0)[0].cost


class Snapshot:
    """Everything about an engine that parameters could change."""

    def __init__(self, eng: Engine):
        self.eng = eng
        eng.router._weights(WHEN, True)
        self.p_obj, self.p_key = eng.model.p, params_key(eng.model.p)
        self.free_time = eng.model.free_time.copy()
        self.traffic = eng.model.traffic_factor(WHEN).copy()
        self.turn_route = eng.router.turn_route.copy()
        self.arc_w = eng.router.arc_w.copy()
        self.cost = trip_cost(eng)

    def assert_unchanged(self):
        eng = self.eng
        assert eng.model.p is self.p_obj and params_key(eng.model.p) == self.p_key
        np.testing.assert_array_equal(eng.model.free_time, self.free_time)
        np.testing.assert_array_equal(eng.model.traffic_factor(WHEN), self.traffic)
        np.testing.assert_array_equal(eng.router.turn_route, self.turn_route)
        np.testing.assert_array_equal(eng.router._weights(WHEN, True), self.arc_w)
        assert trip_cost(eng) == self.cost


def test_default_custom_default_leaves_default_engine_untouched(default_engine):
    before = Snapshot(default_engine)
    prov_default = OpenNavProvider(region="tiny")
    prov_custom = OpenNavProvider(region="tiny", params=slow_params())

    d1 = prov_default.engine([A, C])
    assert d1 is default_engine
    c = prov_custom.engine([A, C])
    assert c is not default_engine
    assert trip_cost(c) > before.cost * 2          # the custom parameters really apply...
    assert c.model.p.signal_delay_s == 400.0
    d2 = prov_default.engine([A, C])
    assert d2 is default_engine                      # ...but only to the custom engine
    before.assert_unchanged()
    assert default_engine.model.p.signal_delay_s == Params().signal_delay_s
    # and a second custom call after going back to default still works
    assert prov_custom.engine([A, C]) is c


def test_custom_engine_shares_graph_and_static_structure_but_not_mutable_state(default_engine):
    c = default_engine.with_params(slow_params())
    d, r = default_engine, default_engine.router
    assert c.graph is d.graph
    assert c.router.t_in is r.t_in and c.router.t_out is r.t_out      # turn topology: shared, read-only
    assert c.router._tree is r._tree and c.router._snap_pts is r._snap_pts
    assert c.model is not d.model and c.router is not r
    assert c.router.model is c.model and r.model is d.model
    assert c.router.turn_route is not r.turn_route
    assert not np.array_equal(c.router.turn_route, r.turn_route)      # signal delay differs
    assert not np.array_equal(c.model.free_time, d.model.free_time)
    # per-query weight caches are separate
    r._weights(WHEN, True)
    c.router._weights(WHEN, True)
    assert c.router.arc_w is not r.arc_w and c.router._cache_key == r._cache_key
    c.router._weights(None, False)
    assert r._cache_key != c.router._cache_key


def test_custom_router_is_reused_across_trips_for_the_same_values(default_engine, monkeypatch):
    built = []
    real = Router.with_model
    monkeypatch.setattr(Router, "with_model", lambda self, m: built.append(m) or real(self, m))
    prov = OpenNavProvider(region="tiny", params=slow_params())
    first = prov.engine([A, C])
    for _ in range(5):
        assert prov.engine([A, C]) is first
    assert len(built) == 1
    # an equal-valued but distinct Params object (another provider) reuses it too
    assert OpenNavProvider(region="tiny", params=slow_params()).engine([A, C]) is first
    assert len(built) == 1
    # params equal to the default's need no custom engine at all
    assert OpenNavProvider(region="tiny", params=Params()).engine([A, C]) is default_engine
    assert len(built) == 1


def test_changed_parameter_values_invalidate_the_custom_engine(default_engine):
    p = slow_params()
    prov = OpenNavProvider(region="tiny", params=p)
    first = prov.engine([A, C])
    cost1 = trip_cost(first)
    p.signal_delay_s = 1.0                            # mutate the caller's object in place
    second = prov.engine([A, C])
    assert second is not first
    assert second.model.p.signal_delay_s == 1.0
    assert trip_cost(second) < cost1
    assert first.model.p.signal_delay_s == 400.0      # the cached engine kept its own copy
    assert trip_cost(first) == cost1
    p.signal_delay_s = 400.0                          # revert: the earlier engine is found again
    assert prov.engine([A, C]) is first


def test_variant_cache_is_bounded(default_engine):
    for i in range(Engine.MAX_VARIANTS + 3):
        p = Params()
        p.signal_delay_s = 100.0 + i
        default_engine.with_params(p)
    assert len(default_engine._variants) == Engine.MAX_VARIANTS


def test_dry_calibration_with_mocked_fit_leaves_default_engine_and_params_file_alone(
        default_engine, monkeypatch, tmp_path):
    before = Snapshot(default_engine)
    params_file = PARAMS_PATH
    file_before = params_file.read_bytes() if params_file.exists() else None
    saved = []
    monkeypatch.setattr(Params, "save", lambda self, *a, **k: saved.append(self))
    monkeypatch.setattr(Params, "load", classmethod(lambda cls, *a, **k: Params()))

    route = calibrate.MatchedRoute(
        case_id="tiny", route_index=0, edges=np.array([0, 2]), start_frac=0.1, end_frac=0.9,
        step_of_edge=np.array([0, 0]), step_static=np.array([100.0]), duration_s=200.0,
        static_s=100.0, departure=WHEN)
    monkeypatch.setattr(calibrate, "collect", lambda engine, case_ids=None, log=print: [route])
    seen = []

    def fake_free_flow(engine, routes, ridge=1.0, log=print):
        assert engine is not default_engine and engine.model.p is not default_engine.model.p
        engine.model.p.time_factor["primary"] = 9.9
        engine.model.p.signal_delay_s = 55.0
        engine.model.recompute()
        seen.append(engine)
        return engine.model.p

    def fake_traffic(engine, routes, log=print):
        engine.model.p.am_amplitude = 7.7
        return engine.model.p

    monkeypatch.setattr(calibrate, "fit_free_flow", fake_free_flow)
    monkeypatch.setattr(calibrate, "fit_traffic", fake_traffic)

    fitted = calibrate.calibrate(region="tiny", save=False, log=lambda *_: None)

    assert fitted.time_factor["primary"] == 9.9 and fitted.am_amplitude == 7.7   # the fit did run
    assert fitted is seen[0].model.p and fitted is not default_engine.model.p
    assert saved == []                                                           # nothing saved
    assert (params_file.read_bytes() if params_file.exists() else None) == file_before
    assert list(tmp_path.iterdir()) == []
    before.assert_unchanged()
    assert default_engine.model.p.time_factor["primary"] == Params().time_factor["primary"]
    assert Engine.load("tiny") is default_engine
    # a following custom provider and default provider are unaffected by the calibration
    assert OpenNavProvider(region="tiny").engine([A, C]) is default_engine
    before.assert_unchanged()


def test_saving_calibration_saves_the_fitted_params_not_the_shared_engines(default_engine, monkeypatch):
    saved = []
    monkeypatch.setattr(Params, "save", lambda self, *a, **k: saved.append(self))
    monkeypatch.setattr(Params, "load", classmethod(lambda cls, *a, **k: Params()))
    route = calibrate.MatchedRoute("tiny", 0, np.array([0, 2]), 0.1, 0.9, np.array([0, 0]),
                                   np.array([100.0]), 200.0, 100.0, WHEN)
    monkeypatch.setattr(calibrate, "collect", lambda engine, case_ids=None, log=print: [route])
    monkeypatch.setattr(calibrate, "fit_free_flow", lambda engine, routes, log=print: setattr(
        engine.model.p, "signal_delay_s", 55.0))
    monkeypatch.setattr(calibrate, "fit_traffic", lambda engine, routes, log=print: None)
    calibrate.calibrate(region="tiny", save=True, log=lambda *_: None)
    assert len(saved) == 1 and saved[0].signal_delay_s == 55.0
    assert default_engine.model.p.signal_delay_s == Params().signal_delay_s
