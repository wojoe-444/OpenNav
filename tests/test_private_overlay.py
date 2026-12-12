"""Private traffic overlays (#78): observations, custom time costs, closures and local calibration.

Everything runs on the generated Fernbrook demo town (examples/fernbrook.py) with sockets
denied: no region data, no params.json writes, no stored Google cases, no network.
Fernbrook's Fern River (x = 7.25 km) is crossed only by three arterial bridges and the
Lakeshore Expressway, so closing a bridge has a predictable effect.
"""
from __future__ import annotations

import json
import socket
import sys
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pytest

import opennav.engine as engine_mod
from opennav import overlay as ov
from opennav.engine import Engine, params_key
from opennav.engine.overlay import OverlayIndex, graph_fingerprint, overlay_engine
from opennav.engine.profile import PARAMS_PATH, Params
from opennav.local_calibration import calibrate_local
from opennav.models import RouteRequest
from opennav.providers.base import ProviderError
from opennav.providers.opennav_local import OpenNavProvider

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
PEAK = datetime(2026, 12, 16, 8, 0)      # a Wednesday, AM peak
MIDDAY = datetime(2026, 12, 16, 12, 0)
SRC = ov.Provenance("synthetic test fixture", "manual")


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def deny(*a, **k):
        raise AssertionError("network access attempted")
    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket, "create_connection", deny)


@pytest.fixture(scope="module")
def town():
    sys.path.insert(0, str(EXAMPLES))
    try:
        import fernbrook
        return fernbrook, Engine(fernbrook.build_graph_in_memory())
    finally:
        sys.path.remove(str(EXAMPLES))


def ll(fb, x, y):
    return fb._ll(x, y)


def req(fb, a="Old Mill", b="Lakeside Hospital", when=PEAK):
    o, d = fb.PLACES[a], fb.PLACES[b]
    return RouteRequest(f"{o.lat},{o.lon}", f"{d.lat},{d.lon}", departure=when)


def expressway_bridge(fb):
    return ov.Road(at=ll(fb, 7.25, 3.25), max_snap_m=5)


def route_edges(view):
    return [set(p.edges) for p in view.router.last_paths]


class Snapshot:
    """Every array and cache of the shared engine an overlay could conceivably change."""

    def __init__(self, eng):
        self.eng = eng
        self.key = params_key(eng.model.p)
        self.free = eng.model.free_time.copy()
        self.peak = eng.model.edge_times(PEAK).copy()
        self.turn = eng.router.turn_route.copy()
        self.t_in, self.t_out = eng.router.t_in, eng.router.t_out
        self.n_arcs = len(eng.router.t_in)
        self.model, self.router = eng.model, eng.router

    def assert_unchanged(self):
        eng = self.eng
        assert eng.model is self.model and eng.router is self.router
        assert params_key(eng.model.p) == self.key
        np.testing.assert_array_equal(eng.model.free_time, self.free)
        np.testing.assert_array_equal(eng.model.edge_times(PEAK), self.peak)
        np.testing.assert_array_equal(eng.router.turn_route, self.turn)
        assert eng.router.t_in is self.t_in and eng.router.t_out is self.t_out
        assert len(eng.router.t_in) == self.n_arcs
        assert not hasattr(eng.router, "last_paths") and not hasattr(eng.model, "index")


def plain(fb, eng, r):
    o, d = (tuple(map(float, s.split(","))) for s in (r.origin, r.destination))
    return OpenNavProvider().route_points(eng, r, o, d)


# ---- baseline: an empty overlay is exactly the shared model
def test_overlay_reads_clock_once(town):
    fb, eng = town
    request = req(fb, when=None)
    ticks = iter([PEAK])
    out = ov.route_with_overlay(eng, request, ov.TrafficOverlay(), clock=lambda: next(ticks))
    assert request.departure is None
    assert out.result.request.departure == PEAK


def test_region_overlay_returns_trip_and_keeps_plain_routing_unchanged(town):
    from opennav import Region
    fb, eng = town
    region = Region(eng, timezone="UTC")
    endpoints = fb.PLACES["Old Mill"], fb.PLACES["Lakeside Hospital"]
    closure = ov.TrafficOverlay("bridge repair", [ov.Closure(expressway_bridge(fb), SRC)])
    before = region.route(*endpoints, depart=PEAK)
    detour = region.route(*endpoints, depart=PEAK, overlay=closure, alternatives=False)
    assert len(detour.options) == len(detour.overlay.routes) == 1
    assert detour.overlay.closures_active[0].provenance == SRC
    assert detour.overlay.routes[0].overlay_s == detour.result.best.duration_s
    assert detour.minutes > before.minutes
    assert before.overlay is None and region.route(*endpoints, depart=PEAK).minutes == before.minutes


def test_empty_overlay_matches_plain_routing(town):
    fb, eng = town
    r = req(fb)
    base = plain(fb, eng, r)
    out = ov.route_with_overlay(eng, r, ov.TrafficOverlay())
    assert [x.duration_s for x in out.result.routes] == pytest.approx([x.duration_s for x in base.routes], abs=1e-6)
    assert [x.summary for x in out.result.routes] == [x.summary for x in base.routes]
    for est, route in zip(out.routes, out.result.routes):
        assert est.applied == []
        assert est.modeled_s == pytest.approx(est.overlay_s, abs=1e-6)
        assert est.free_flow_s == pytest.approx(route.static_duration_s)
        assert est.free_flow_s < est.modeled_s  # peak traffic on the shared model
    assert not any("overlay" in w for x in out.result.routes for w in x.warnings)


# ---- closures
def test_closure_reroutes_and_only_inside_its_window(town):
    fb, eng = town
    r = req(fb)
    bridge = OverlayIndex.build(eng, ov.TrafficOverlay(entries=[ov.Closure(expressway_bridge(fb), SRC)])).edges[0]
    base = ov.route_with_overlay(eng, r, ov.TrafficOverlay())
    assert "Lakeshore" in base.result.best.summary
    assert set(bridge.tolist()) & set(engine_path_edges(eng, r))  # the eastbound direction is driven

    works = ov.TimeWindow(valid_from=datetime(2026, 12, 14), valid_until=datetime(2026, 12, 19))
    o = ov.TrafficOverlay("roadworks", [ov.Closure(expressway_bridge(fb), ov.Provenance("county notice", "manual"),
                                                   window=works, reason="bridge deck repair")])
    out = ov.route_with_overlay(eng, r, o)
    view = overlay_engine(eng, o, PEAK)
    view.router.search(view.router.snap(*map(float, r.origin.split(","))),
                       view.router.snap(*map(float, r.destination.split(","))), PEAK, alternatives=2)
    for edges in route_edges(view):
        assert not edges & set(bridge.tolist())
    assert "Lakeshore" not in out.result.best.summary
    assert out.result.best.duration_s > base.result.best.duration_s
    assert [c.provenance.source for c in out.closures_active] == ["county notice"]
    # the closure is a reroute, not extra time on the same path: modeled == overlay along the detour
    assert out.routes[0].modeled_s == pytest.approx(out.routes[0].overlay_s)

    after = ov.route_with_overlay(eng, req(fb, when=datetime(2026, 12, 23, 8, 0)), o)  # a week later
    assert "Lakeshore" in after.result.best.summary and after.closures_active == []


def engine_path_edges(eng, r):
    o, d = (tuple(map(float, s.split(","))) for s in (r.origin, r.destination))
    return eng.router.search(eng.router.snap(*o), eng.router.snap(*d), r.departure, alternatives=0)[0].edges


def test_closed_endpoint_uses_open_direction_or_fails_clearly(town):
    fb, eng = town
    birch = ll(fb, 0.6, 0.5)  # Old Mill snaps onto Birch St (y = 0.5), between 1st and 2nd Ave
    both = ov.TrafficOverlay(entries=[ov.Closure(ov.Road(at=birch, max_snap_m=5), SRC)])
    with pytest.raises(ProviderError, match="origin is on a road closed"):
        ov.route_with_overlay(eng, req(fb), both)
    east = ov.TrafficOverlay(entries=[ov.Closure(ov.Road(at=birch, heading_deg=90, max_snap_m=5), SRC)])
    out = ov.route_with_overlay(eng, req(fb), east)  # westbound still open: start heading west
    assert out.result.best.steps[0].instruction.startswith("Head west")


# ---- observations and live snapshots
def test_speed_observation_replaces_modeled_time_in_window_only(town):
    fb, eng = town
    commute = ov.TimeWindow(days=(0, 1, 2, 3, 4), start="07:00", end="09:30")
    obs = ov.SpeedObservation(ov.Road(at=ll(fb, 7.25, 3.25), heading_deg=90, max_snap_m=5), speed_kph=20.0,
                              provenance=ov.Provenance("my phone log", "observation", "2026-11"), window=commute)
    o = ov.TrafficOverlay("commute", [obs])
    idx = OverlayIndex.build(eng, o)
    edges = idx.edges[0]
    assert len(edges) == 1  # eastbound only
    view = overlay_engine(eng, o, PEAK, index=idx)
    t = view.model.edge_times(PEAK)
    assert t[edges[0]] == pytest.approx(eng.graph.length_m[edges[0]] / (20.0 / 3.6))
    others = np.ones(eng.graph.n_edges, bool)
    others[edges] = False
    np.testing.assert_array_equal(t[others], eng.model.edge_times(PEAK)[others])
    # outside the window, and for free-flow queries, observations do nothing
    np.testing.assert_array_equal(view.model.edge_times(MIDDAY), eng.model.edge_times(MIDDAY))
    np.testing.assert_array_equal(view.model.edge_times(PEAK, traffic=False), eng.model.free_time)

    out = ov.route_with_overlay(eng, req(fb), o)
    base = ov.route_with_overlay(eng, req(fb), ov.TrafficOverlay())
    # 20 km/h on the 3.5 km bridge stretch makes the expressway lose
    assert "Lakeshore" not in out.result.best.summary
    assert base.routes[0].applied == []
    # if the route still drives it, the entry is reported with its provenance and its seconds
    slow = ov.TrafficOverlay("mild", [ov.SpeedObservation(obs.road, 80.0, obs.provenance, window=commute)])
    m = ov.route_with_overlay(eng, req(fb), slow)
    assert "Lakeshore" in m.result.best.summary
    (a,) = m.routes[0].applied
    assert a.type == "speed" and a.provenance.source == "my phone log" and a.edges_on_route == 1
    assert a.delta_s != 0
    assert m.routes[0].overlay_s == pytest.approx(m.routes[0].modeled_s + a.delta_s)
    assert any("private overlay" in w for w in m.result.best.warnings)


def test_observations_average_by_travel_time(town):
    fb, eng = town
    road = ov.Road(at=ll(fb, 7.25, 3.25), heading_deg=90, max_snap_m=5)
    o = ov.TrafficOverlay(entries=[ov.SpeedObservation(road, 30.0, SRC), ov.SpeedObservation(road, 60.0, SRC, samples=2)])
    e = OverlayIndex.build(eng, o).edges[0][0]
    t = overlay_engine(eng, o, PEAK).model.edge_times(PEAK)[e]
    L = eng.graph.length_m[e]
    assert t == pytest.approx((L / (30 / 3.6) + 2 * L / (60 / 3.6)) / 3)


def test_live_snapshot_expires(town):
    fb, eng = town
    taken = datetime(2026, 12, 16, 7, 50)
    snap = ov.live_snapshot({ov.Road(at=ll(fb, 7.25, 3.25), max_snap_m=5): 15.0}, taken,
                            ov.Provenance("pasted from my own traffic camera", "observation"), valid_for_min=15)
    assert snap[0].provenance.kind == "snapshot" and snap[0].observed_at == taken
    o = ov.TrafficOverlay("snapshot", snap)
    view = overlay_engine(eng, o, PEAK)
    e = OverlayIndex.build(eng, o).edges[0]
    at = lambda when: view.model.edge_times(when)[e]  # noqa: E731
    np.testing.assert_allclose(at(datetime(2026, 12, 16, 8, 0)), eng.graph.length_m[e] / (15 / 3.6))
    np.testing.assert_array_equal(at(datetime(2026, 12, 16, 8, 5)), eng.model.edge_times(datetime(2026, 12, 16, 8, 5))[e])
    # same weekday and clock a week later: not the same moment, so not reused from the weights cache
    w1 = view.router._weights(PEAK, True).copy()
    w2 = view.router._weights(PEAK + timedelta(days=7), True)
    assert not np.array_equal(w1, w2)


# ---- custom time costs
def test_time_cost_is_exact_and_applies_to_free_flow_too(town):
    fb, eng = town
    road = ov.Road(at=ll(fb, 7.25, 3.25), max_snap_m=5)
    o = ov.TrafficOverlay(entries=[ov.TimeCost(road, SRC, multiplier=1.5, extra_s=30.0),
                                   ov.TimeCost(road, SRC, multiplier=2.0)])
    e = OverlayIndex.build(eng, o).edges[0]
    view = overlay_engine(eng, o, PEAK)
    np.testing.assert_allclose(view.model.edge_times(PEAK, traffic=False)[e], eng.model.free_time[e] * 3.0 + 30.0)
    np.testing.assert_allclose(view.model.edge_times(PEAK)[e], eng.model.edge_times(PEAK)[e] * 3.0 + 30.0)
    # time costs are not traffic: congestion labels see only the shared model (no observations here)
    np.testing.assert_allclose(view.model.traffic_factor(PEAK), eng.model.traffic_factor(PEAK))


def test_school_zone_cost_in_window(town):
    fb, eng = town
    r = req(fb, "Old Mill", "Fernbrook Station")
    base = ov.route_with_overlay(eng, r, ov.TrafficOverlay())
    zone = ov.TimeCost(ov.Road(at=ll(fb, 1.0, 1.25)), ov.Provenance("school zone sign", "manual"), extra_s=45.0,
                       window=ov.TimeWindow(days=(0, 1, 2, 3, 4), start="07:30", end="08:30"))
    out = ov.route_with_overlay(eng, r, ov.TrafficOverlay("school", [zone]))
    # Mill Road is still the best way: one directed edge of the zone is driven, whole, so +45 s exactly
    assert out.result.best.summary == base.result.best.summary
    (a,) = out.routes[0].applied
    assert (a.type, a.edges_on_route, a.provenance.source) == ("time_cost", 1, "school zone sign")
    assert a.delta_s == pytest.approx(45.0)
    assert out.routes[0].overlay_s == pytest.approx(base.routes[0].overlay_s + 45.0)
    assert out.routes[0].modeled_s == pytest.approx(base.routes[0].modeled_s)
    later = ov.route_with_overlay(eng, req(fb, "Old Mill", "Fernbrook Station", MIDDAY), ov.TrafficOverlay("s", [zone]))
    assert all(not est.applied for est in later.routes)


# ---- isolation: the shared engine is never mutated
def test_overlays_never_mutate_the_shared_engine(town, monkeypatch):
    fb, eng = town
    monkeypatch.setitem(engine_mod._LOADED, "fernbrook", eng)
    before = Snapshot(eng)
    file_before = PARAMS_PATH.read_bytes() if PARAMS_PATH.exists() else None
    plain_before = plain(fb, eng, req(fb))
    o = ov.TrafficOverlay("everything", [
        ov.Closure(expressway_bridge(fb), SRC),
        ov.SpeedObservation(ov.Road(at=ll(fb, 4.0, 1.25)), 10.0, SRC),
        ov.TimeCost(ov.Road(at=ll(fb, 1.0, 0.75)), SRC, multiplier=3.0, extra_s=120.0),
    ])
    for when in (PEAK, MIDDAY, None):
        ov.route_with_overlay(eng, req(fb, when=when), o, clock=lambda: PEAK)
    before.assert_unchanged()
    plain_after = plain(fb, eng, req(fb))
    assert [x.duration_s for x in plain_after.routes] == [x.duration_s for x in plain_before.routes]
    assert [x.summary for x in plain_after.routes] == [x.summary for x in plain_before.routes]
    assert engine_mod._LOADED["fernbrook"] is eng and not eng._variants
    assert (PARAMS_PATH.read_bytes() if PARAMS_PATH.exists() else None) == file_before


def test_view_shares_static_structure(town):
    fb, eng = town
    o = ov.TrafficOverlay(entries=[ov.TimeCost(expressway_bridge(fb), SRC, extra_s=5.0)])
    view = overlay_engine(eng, o, PEAK)
    assert view.graph is eng.graph and view.router._tree is eng.router._tree
    assert view.router.t_in is eng.router.t_in  # no closure: no arc copy at all
    closed = overlay_engine(eng, ov.TrafficOverlay(entries=[ov.Closure(expressway_bridge(fb), SRC)]), PEAK)
    assert closed.router.t_in is not eng.router.t_in and len(closed.router.t_in) < len(eng.router.t_in)


# ---- edge ids, headings and the graph pin
def test_edge_id_entries_require_this_graphs_fingerprint(town):
    fb, eng = town
    e = OverlayIndex.build(eng, ov.TrafficOverlay(entries=[ov.Closure(expressway_bridge(fb), SRC)])).edges[0]
    entry = ov.Closure(ov.Road(edges=tuple(e)), SRC)
    with pytest.raises(ov.OverlayError, match="graph_fingerprint"):
        OverlayIndex.build(eng, ov.TrafficOverlay(entries=[entry]))
    with pytest.raises(ov.OverlayError, match="graph_fingerprint"):
        OverlayIndex.build(eng, ov.TrafficOverlay(entries=[entry], graph_fingerprint="g1:somethingelse"))
    pinned = ov.TrafficOverlay(entries=[entry], graph_fingerprint=graph_fingerprint(eng.graph))
    np.testing.assert_array_equal(OverlayIndex.build(eng, pinned).edges[0], e)
    with pytest.raises(ov.OverlayError, match="outside"):
        OverlayIndex.build(eng, ov.TrafficOverlay(entries=[ov.Closure(ov.Road(edges=(10**9,)), SRC)],
                                                  graph_fingerprint=graph_fingerprint(eng.graph)))


def test_road_point_must_be_near_a_road(town):
    fb, eng = town
    far = ov.TrafficOverlay(entries=[ov.Closure(ov.Road(at=ll(fb, 0.25, 0.25), max_snap_m=10), SRC)])
    with pytest.raises(ov.OverlayError, match="away"):
        OverlayIndex.build(eng, far)


# ---- data model: units, provenance, windows, JSON
def test_window_wraps_midnight_and_bounds():
    w = ov.TimeWindow(days=(4,), start="22:00", end="02:00")  # Friday night
    fri, sat = datetime(2026, 12, 18), datetime(2026, 12, 19)
    assert w.contains(fri.replace(hour=23)) and w.contains(sat.replace(hour=1, minute=59))
    assert not w.contains(sat.replace(hour=2)) and not w.contains(sat.replace(hour=23))
    assert not w.contains(fri.replace(hour=1))  # Friday 01:00 belongs to Thursday night
    b = ov.TimeWindow(valid_from=fri, valid_until=sat)
    assert b.contains(fri) and not b.contains(sat) and not b.always and ov.ALWAYS.always
    with pytest.raises(ov.OverlayError):
        ov.TimeWindow(start="25:00")
    with pytest.raises(ov.OverlayError):
        ov.TimeWindow(valid_from=sat, valid_until=fri)


def test_entries_validate_units_and_provenance():
    road = ov.Road(at=(0.02, 0.02))
    with pytest.raises(ov.OverlayError, match="source"):
        ov.Provenance("")
    with pytest.raises(ov.OverlayError, match="kind"):
        ov.Provenance("x", "google")
    with pytest.raises(ov.OverlayError, match="Closure"):
        ov.SpeedObservation(road, 0.0, SRC)
    with pytest.raises(ov.OverlayError):
        ov.SpeedObservation(road, 900.0, SRC)
    with pytest.raises(ov.OverlayError):
        ov.TimeCost(road, SRC, extra_s=-5)
    with pytest.raises(ov.OverlayError, match="exactly one"):
        ov.Road()
    with pytest.raises(ov.OverlayError, match="exactly one"):
        ov.Road(at=(0, 0), edges=(1,))


def test_json_round_trip_and_unitless_keys_are_rejected(tmp_path):
    o = ov.TrafficOverlay("mine", [
        ov.SpeedObservation(ov.Road(at=(0.02, 0.03), heading_deg=90), 22.5, ov.Provenance("log", "observation", "2026-11"),
                            window=ov.TimeWindow(days=(0, 1), start="07:00", end="09:00"),
                            observed_at=datetime(2026, 11, 3, 8, 10), samples=4),
        ov.TimeCost(ov.Road(edges=(3, 4)), SRC, multiplier=1.2, extra_s=10.0),
        ov.Closure(ov.Road(at=(0.02, 0.04)), SRC, window=ov.TimeWindow(valid_until=datetime(2027, 1, 1)), reason="works"),
    ], graph_fingerprint="g1:abc")
    p = o.save(tmp_path / "overlay.json")
    assert ov.TrafficOverlay.load(p) == o
    d = json.loads(p.read_text())
    d["entries"][0]["speed"] = d["entries"][0].pop("speed_kph")
    with pytest.raises(ov.OverlayError, match="did you mean 'speed_kph'"):
        ov.TrafficOverlay.from_dict(d)
    d = o.to_dict()
    d["entries"][1]["delay"] = 5
    with pytest.raises(ov.OverlayError, match="extra_s"):
        ov.TrafficOverlay.from_dict(d)
    d = o.to_dict()
    del d["entries"][2]["provenance"]
    with pytest.raises(ov.OverlayError, match="provenance"):
        ov.TrafficOverlay.from_dict(d)
    with pytest.raises(ov.OverlayError, match="version"):
        ov.TrafficOverlay.from_dict({**o.to_dict(), "version": 99})


def test_route_with_overlay_never_geocodes(town):
    fb, eng = town
    with pytest.raises(ProviderError, match="lat,lon"):
        ov.route_with_overlay(eng, RouteRequest("Old Mill", "Harbor Market", departure=PEAK), ov.TrafficOverlay())


# ---- local calibration (separate from Google-case calibration)
def residential_observations(fb, eng, slower: float, n: int, when=PEAK):
    out = []
    for k in range(n):
        x = (0.5, 1.5, 2.0, 2.5, 3.0)[k]  # residential N-S avenues (1.0 is Mill Road, an arterial)
        road = ov.Road(at=ll(fb, x, 2.25), heading_deg=0, max_snap_m=5)
        e = OverlayIndex.build(eng, ov.TrafficOverlay(entries=[ov.Closure(road, SRC)])).edges[0]
        t = eng.model.edge_times(when)[e].sum() * slower
        out.append(ov.SpeedObservation(road, float(eng.graph.length_m[e].sum() / t * 3.6),
                                       ov.Provenance(f"probe {k}", "observation"), observed_at=when))
    return out


def test_local_calibration_recovers_a_ratio_without_touching_shared_state(town, monkeypatch):
    fb, eng = town
    from opennav import calibrate, cases
    monkeypatch.setattr(Params, "save", lambda *a, **k: pytest.fail("local calibration must not save params"))
    for mod, name in ((cases, "list_cases"), (calibrate, "collect")):
        if hasattr(mod, name):
            monkeypatch.setattr(mod, name, lambda *a, **k: pytest.fail("local calibration must not read cases"))
    before = Snapshot(eng)
    obs = residential_observations(fb, eng, 1.3, 4)
    fit = calibrate_local(eng, obs + [ov.Closure(ov.Road(at=(0.02, 0.02)), SRC)])
    g = fit.groups["residential"]
    assert g.applied and g.samples == 4 and g.ratio_raw == pytest.approx(1.3, rel=1e-6)
    assert fit.params.time_factor["residential"] == pytest.approx(eng.model.p.time_factor["residential"] * 1.3)
    assert fit.params is not eng.model.p and fit.skipped == [(4, "not a speed observation")]
    assert fit.provenance.kind == "calibration" and "probe 0" in fit.provenance.source
    mine = eng.with_params(fit.params)
    assert mine is not eng
    from opennav.engine.graph import F_LINK, RESIDENTIAL
    res = (eng.graph.cls == RESIDENTIAL) & ((eng.graph.flags & F_LINK) == 0)
    np.testing.assert_allclose(mine.model.free_time[res], eng.model.free_time[res] * 1.3)
    np.testing.assert_array_equal(mine.model.free_time[~res], eng.model.free_time[~res])
    eng._variants.clear()
    before.assert_unchanged()


def test_local_calibration_needs_enough_samples_and_clips(town):
    fb, eng = town
    few = calibrate_local(eng, residential_observations(fb, eng, 1.3, 2), min_samples=3)
    assert not few.groups["residential"].applied and few.groups["residential"].ratio_applied == 1.0
    assert params_key(few.params) == params_key(eng.model.p)
    wild = calibrate_local(eng, residential_observations(fb, eng, 5.0, 3), min_samples=3)
    assert wild.groups["residential"].ratio_applied == 2.0
    untimed = [ov.SpeedObservation(o.road, o.speed_kph, o.provenance) for o in residential_observations(fb, eng, 1.3, 3)]
    assert calibrate_local(eng, untimed).skipped == [(0, "no observed_at"), (1, "no observed_at"), (2, "no observed_at")]


def test_overlay_benchmark_smoke(capsys):
    sys.path.insert(0, str(EXAMPLES.parent / "benchmarks"))
    try:
        import overlay_benchmark
    finally:
        sys.path.remove(str(EXAMPLES.parent / "benchmarks"))
    assert overlay_benchmark.main(["--grid", "24", "--trips", "3", "--entries", "12"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["shared_engine_unchanged"] and report["trips"] == 3 and report["closures"] == 4
