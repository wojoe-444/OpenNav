"""Region.matrix / Region.iter_matrix (#71): many-to-many summary routing, fully offline.

Every cell must equal what `Region.route(o, d, depart, alternatives=False)` reports for that pair (the
single best route, meters and seconds), in input order, duplicates included; unroutable cells are NaN
with a status, never a number. With alternatives on, `Region.route` re-ranks its candidates by reported
ETA, so its recommended route can be a different one of its options; the matrix cell is always among them.
"""
from __future__ import annotations

import math
import socket
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import numpy as np
import pytest

import opennav as nav
from opennav import matrix as mx
from opennav.api import Region
from opennav.engine import batch_search
from opennav.engine.profile import CostModel, Params
from opennav.engine.search import Router
from opennav.engine.summary import route_summary

from test_engine import ONE_WAY, S, _graph, network, seg

NY = ZoneInfo("America/New_York")
PEAK = datetime(2026, 11, 18, 8, 15, tzinfo=NY)    # Wednesday AM peak
NIGHT = datetime(2026, 11, 22, 3, 0, tzinfo=NY)    # Sunday night

# Spread over the six-node test network (lat 0..0.01, lon 0..0.02), incl. points on every segment.
POINTS = [(0.01, 0.0), (0.01, 0.002), (0.01, 0.005), (0.01, 0.01), (0.01, 0.015), (0.01, 0.02),
          (0.0, 0.0), (0.0, 0.004), (0.0, 0.01), (0.0, 0.016), (0.0, 0.02),
          (0.005, 0.01), (0.005, 0.02), (0.005, 0.0), (0.009, 0.009), (0.001, 0.011)]
NOWHERE = (10.0, 10.0)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*a, **k):
        raise AssertionError("network access attempted")
    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket, "create_connection", deny)


@pytest.fixture(autouse=True)
def traffic(monkeypatch):
    """Time- and edge-dependent congestion, so wrong weights or a wrong departure would show."""
    def factor(self, when):
        scale = 1.0 + 0.5 * (when.hour % 12) / 12.0
        return scale * (1.0 + 0.15 * (np.arange(self.g.n_edges) % 7))
    monkeypatch.setattr(CostModel, "traffic_factor", factor)


def _engine(g):
    model = CostModel(g, Params())
    router = Router(g, model)
    snap = router.snap

    def limited_snap(lat, lon, *a, **k):  # the test graph has no snap radius; (10, 10) is "no road nearby"
        if lat > 5:
            raise ValueError(f"no drivable road near {lat},{lon}")
        return snap(lat, lon, *a, **k)
    router.snap = limited_snap
    return SimpleNamespace(graph=g, model=model, router=router)


@pytest.fixture()
def region(tmp_path):
    return Region(_engine(network(tmp_path)), "testville")


@pytest.fixture()
def oneway(tmp_path):
    """P -> Q -> R, one-way only: anything behind the origin is unreachable."""
    P = {"P": (0, 0), "Q": (S, 0), "R": (2 * S, 0)}
    g = _graph(tmp_path, [seg("PQ", [P["P"], P["Q"]], [("P", 0), ("Q", 1)], access=ONE_WAY),
                          seg("QR", [P["Q"], P["R"]], [("Q", 0), ("R", 1)], access=ONE_WAY)])
    return Region(_engine(g), "oneway")


def _route_or_error(region, o, d, when):
    try:
        t = region.route(o, d, depart=when, alternatives=False)
    except ValueError as e:
        return str(e)
    return t.result.best.distance_m, t.result.best.duration_s


def _assert_parity(region, m, when):
    n, k = m.shape
    for i in range(n):
        for j in range(k):
            cell = m[i, j]
            want = _route_or_error(region, m.origins[i], m.destinations[j], when)
            if isinstance(want, str):
                assert not cell.ok and math.isnan(cell.distance_m) and math.isnan(cell.duration_s)
                assert cell.error == " ".join(want.split())
            else:
                assert cell.ok, (i, j, cell)
                assert (cell.distance_m, cell.duration_s) == pytest.approx(want, rel=1e-12, abs=0)


# ---- parity
def test_every_cell_equals_region_route(region):
    m = region.matrix(POINTS, depart=PEAK)
    assert m.shape == (len(POINTS), len(POINTS)) and m.ok.all()
    _assert_parity(region, m, PEAK)


def test_cell_is_always_one_of_the_default_trips_options(region):
    m = region.matrix(POINTS, depart=PEAK)
    recommended = region.matrix(POINTS, depart=PEAK, alternatives=True)
    chunks = list(region.iter_matrix(POINTS, depart=PEAK, chunk_rows=3, alternatives=True))
    np.testing.assert_array_equal(np.vstack([c.duration_s for c in chunks]), recommended.duration_s)
    np.testing.assert_array_equal(np.vstack([c.distance_m for c in chunks]), recommended.distance_m)
    reranked = 0
    for i, o in enumerate(POINTS):
        for j, d in enumerate(POINTS):
            trip = region.route(o, d, depart=PEAK)  # alternatives on, as by default
            assert recommended.duration_s[i, j] == trip.result.best.duration_s
            assert recommended.distance_m[i, j] == trip.distance_m
            options = [(r.distance_m, r.duration_s) for r in trip.result.routes]
            cell = (m.distance_m[i, j], m.duration_s[i, j])
            assert any(cell == pytest.approx(opt, rel=1e-12, abs=0) for opt in options), (i, j)
            assert trip.result.best.duration_s <= m.duration_s[i, j] * (1 + 1e-12)
            reranked += cell != pytest.approx((trip.distance_m, trip.result.best.duration_s), rel=1e-12, abs=0)
    assert reranked < len(POINTS) ** 2  # mostly identical; the rest are re-ranked alternatives


def test_rectangular_with_failures_matches_route_cell_by_cell(region):
    origins = POINTS[:5] + [NOWHERE]
    dests = [NOWHERE] + POINTS[5:]
    m = region.matrix(origins, dests, depart=PEAK)
    assert m.shape == (6, len(dests))
    _assert_parity(region, m, PEAK)
    assert (m.status[:, 0] == mx.NO_ROAD).all() and (m.status[5] == mx.NO_ROAD).all()
    assert m.ok[:5, 1:].all()


def test_unreachable_is_a_status_not_a_number(oneway):
    o, behind, ahead = (0.0, S * 1.5), (0.0, S * 0.5), (0.0, S * 1.8)
    m = oneway.matrix([o], [behind, ahead, behind], depart=PEAK)
    assert list(m.status[0]) == [mx.UNREACHABLE, mx.OK, mx.UNREACHABLE]
    assert np.isnan(m.duration_s[0, [0, 2]]).all() and np.isnan(m.distance_m[0, [0, 2]]).all()
    assert "no route found" in m.errors[(0, 0)] and m.errors[(0, 0)] == m.errors[(0, 2)]
    assert (0, 1) not in m.errors
    with pytest.raises(ValueError, match="no route found"):
        oneway.route(o, behind, depart=PEAK)
    _assert_parity(oneway, m, PEAK)
    assert m.counts() == {"ok": 1, "unreachable": 2, "no_road": 0, "error": 0}


def test_parity_holds_when_every_shared_answer_is_declined(region, monkeypatch):
    shared = region.matrix(POINTS[:8], depart=PEAK)
    monkeypatch.setattr(batch_search, "shared_origin_summaries", lambda e, o, w, ds: [None] * len(ds))
    alone = region.matrix(POINTS[:8], depart=PEAK)
    np.testing.assert_array_equal(shared.duration_s, alone.duration_s)
    np.testing.assert_array_equal(shared.distance_m, alone.distance_m)


def test_one_shared_search_per_distinct_origin(region, monkeypatch):
    calls = []
    real = batch_search.shared_origin_summaries

    def spy(engine, origin, departure, dests):
        calls.append((origin, len(dests)))
        return real(engine, origin, departure, dests)
    monkeypatch.setattr(batch_search, "shared_origin_summaries", spy)
    origins = [POINTS[0], POINTS[3], POINTS[0], POINTS[7]]
    region.matrix(origins, POINTS + POINTS[:3], depart=PEAK, chunk_rows=10)
    assert [c[0] for c in calls] == [POINTS[0], POINTS[3], POINTS[7]]  # repeated origin reused in-chunk
    assert all(n == len(POINTS) for _, n in calls)                     # repeated destinations searched once


def test_traffic_off_region_matches_its_own_routes(tmp_path):
    reg = Region(_engine(network(tmp_path)), "static", traffic=False)
    m = reg.matrix(POINTS[:6], POINTS[6:12], depart=PEAK)
    _assert_parity(reg, m, PEAK)
    night = reg.matrix(POINTS[:6], POINTS[6:12], depart=NIGHT)
    np.testing.assert_array_equal(m.duration_s, night.duration_s)  # no traffic: time of day is moot


# ---- order, duplicates, units
def test_stable_order_and_duplicate_coordinates(region):
    origins = [POINTS[2], POINTS[9], POINTS[2], POINTS[2]]
    dests = [POINTS[5], POINTS[5], POINTS[0], POINTS[5]]
    m = region.matrix(origins, dests, depart=PEAK, chunk_rows=1)
    assert m.origins == tuple(nav.LatLon(*p) for p in origins)
    assert m.destinations == tuple(nav.LatLon(*p) for p in dests)
    for i in (2, 3):
        np.testing.assert_array_equal(m.duration_s[i], m.duration_s[0])
    for j in (1, 3):
        np.testing.assert_array_equal(m.duration_s[:, j], m.duration_s[:, 0])
    assert m.duration_s[0, 0] != m.duration_s[1, 0]
    cells = list(m.cells())
    assert [(c.origin_index, c.destination_index) for c in cells] == [(i, j) for i in range(4) for j in range(4)]
    _assert_parity(region, m, PEAK)


def test_units_are_meters_and_seconds_like_trip(region):
    m = region.matrix(POINTS[:3], POINTS[3:6], depart=PEAK)
    t = region.route(POINTS[1], POINTS[4], depart=PEAK)
    c = m[1, 1]
    assert c.minutes == pytest.approx(t.minutes, rel=1e-12) and c.miles == pytest.approx(t.miles, rel=1e-12)
    assert c.km == pytest.approx(t.km, rel=1e-12) and c.distance_m == pytest.approx(t.distance_m, rel=1e-12)
    np.testing.assert_allclose(m.minutes, m.duration_s / 60)
    np.testing.assert_allclose(m.miles, m.distance_m / 1609.344)
    np.testing.assert_allclose(m.km, m.distance_m / 1000)
    assert m[-1, -1] == m[2, 2]
    rec = m.to_records()
    assert len(rec) == 9 and rec[4]["duration_s"] == c.duration_s and rec[4]["status"] == "ok"


def test_failed_cells_serialize_as_none(oneway):
    m = oneway.matrix([(0.0, S * 1.5)], [(0.0, S * 0.5)], depart=PEAK)
    (rec,) = m.to_records()
    assert rec["distance_m"] is None and rec["duration_s"] is None and rec["status"] == "unreachable"


# ---- departure
def test_departure_is_read_in_the_region_zone(region):
    local = region.matrix(POINTS[:4], depart=datetime(2026, 11, 18, 8, 15))  # naive = region-local
    assert local.departure == PEAK and local.departure.tzinfo is not None
    utc = region.matrix(POINTS[:4], depart=PEAK.astimezone(timezone.utc))  # same instant, other zone
    assert utc.departure.utcoffset() == timedelta(hours=-5)
    np.testing.assert_array_equal(local.duration_s, utc.duration_s)
    text = region.matrix(POINTS[:4], depart="2026-11-18 08:15")
    np.testing.assert_array_equal(local.duration_s, text.duration_s)
    night = region.matrix(POINTS[:4], depart=NIGHT)
    off = ~np.eye(4, dtype=bool)
    assert (night.duration_s[off] != local.duration_s[off]).any()  # the departure really is modeled
    _assert_parity(region, night, NIGHT)


def test_now_is_resolved_once(region, monkeypatch):
    seen = []
    real = route_summary

    def spy(engine, o, d, when):
        seen.append(when)
        return real(engine, o, d, when)
    monkeypatch.setattr("opennav.engine.summary.route_summary", spy)
    monkeypatch.setattr(batch_search, "shared_origin_summaries", lambda e, o, w, ds: [None] * len(ds))
    m = region.matrix(POINTS[:3])
    assert len(seen) == 9 and set(seen) == {m.departure}


# ---- streaming and bounds
def test_chunks_are_bounded_ordered_and_equal_to_the_dense_matrix(region):
    dense = region.matrix(POINTS, POINTS[:7], depart=PEAK)
    chunks = list(region.iter_matrix(POINTS, POINTS[:7], depart=PEAK, chunk_rows=3))
    assert [c.origin_start for c in chunks] == list(range(0, len(POINTS), 3))
    assert all(c.shape[0] <= 3 and c.shape[1] == 7 for c in chunks)
    assert sum(c.shape[0] for c in chunks) == len(POINTS)
    np.testing.assert_array_equal(np.vstack([c.duration_s for c in chunks]), dense.duration_s)
    np.testing.assert_array_equal(np.vstack([c.distance_m for c in chunks]), dense.distance_m)
    assert chunks[1].cell(4, 2) == dense[4, 2] and chunks[1].departure == PEAK
    with pytest.raises(IndexError):
        chunks[1].cell(0, 0)


def test_streaming_is_lazy(region, monkeypatch):
    it = region.iter_matrix(POINTS, depart=PEAK, chunk_rows=2)
    calls = []
    real = batch_search.shared_origin_summaries
    monkeypatch.setattr(batch_search, "shared_origin_summaries",
                        lambda *a: calls.append(1) or real(*a))
    first = next(it)
    assert first.shape == (2, len(POINTS)) and len(calls) == 2  # only the first chunk was routed


def test_chunk_cell_cap(region, monkeypatch):
    monkeypatch.setattr(mx, "MAX_CHUNK_CELLS", 2 * len(POINTS))
    chunks = list(region.iter_matrix(POINTS, depart=PEAK, chunk_rows=100))
    assert max(c.shape[0] for c in chunks) == 2
    monkeypatch.setattr(mx, "MAX_CHUNK_CELLS", 1)  # a single row is the smallest unit
    assert {c.shape[0] for c in region.iter_matrix(POINTS[:3], depart=PEAK)} == {1}


def test_dense_matrix_refuses_too_many_cells(region, monkeypatch):
    monkeypatch.setattr(mx, "MAX_MATRIX_CELLS", 10)
    with pytest.raises(ValueError, match="iter_matrix"):
        region.matrix(POINTS[:4], depart=PEAK)
    assert region.matrix(POINTS[:3], POINTS[:3], depart=PEAK).shape == (3, 3)


def test_empty_inputs(region):
    assert region.matrix([], POINTS[:2], depart=PEAK).shape == (0, 2)
    assert region.matrix(POINTS[:2], [], depart=PEAK).shape == (2, 0)
    assert list(region.iter_matrix([], depart=PEAK)) == []


# ---- errors
@pytest.mark.parametrize("bad", [0, -1, 1.5, True, "4"])
def test_bad_chunk_rows(region, bad):
    with pytest.raises(ValueError, match="chunk_rows"):
        region.matrix(POINTS[:2], depart=PEAK, chunk_rows=bad)


def test_bad_inputs_fail_before_any_routing(region, monkeypatch):
    monkeypatch.setattr("opennav.matrix.iter_matrix_chunks", lambda *a, **k: pytest.fail("routed"))
    with pytest.raises(ValueError, match=r"destinations\[1\]"):
        region.matrix(POINTS[:2], [POINTS[0], (91, 0)], depart=PEAK)
    with pytest.raises(ValueError, match=r"origins\[0\]"):
        region.iter_matrix(["nan,1"], depart=PEAK)
    with pytest.raises(TypeError):
        region.matrix("0.0,0.0", depart=PEAK)
    bounded = Region(region.engine, "testville", bbox=(-0.01, -0.01, 0.03, 0.02))
    with pytest.raises(ValueError, match=r"origins\[1\].*outside region"):
        bounded.matrix([POINTS[0], (1.0, 1.0)], depart=PEAK)


def test_a_crashing_cell_is_an_error_cell_not_a_crash(region):
    def one(o, d):
        if d == POINTS[1]:
            raise RuntimeError("boom")
        return route_summary(region.engine, o, d, PEAK)
    chunks = mx.iter_matrix_chunks(region.engine, POINTS[:2], POINTS[:3], PEAK, route_one=one)
    m = mx.Matrix.from_chunks(POINTS[:2], POINTS[:3], PEAK, chunks)
    assert list(m.status[:, 1]) == [mx.ERROR, mx.ERROR]
    assert m.errors[(0, 1)] == "routing failed: RuntimeError: boom"
    assert m.ok[:, [0, 2]].all()


def test_bad_shared_answers_fall_back(region):
    def shared(o, ds):
        return [(float("nan"), 1.0)] + [(-1.0, 2.0)] + [None] * (len(ds) - 2)
    one = lambda o, d: route_summary(region.engine, o, d, PEAK)  # noqa: E731
    got = mx.Matrix.from_chunks(POINTS[:3], POINTS[:4], PEAK,
                                mx.iter_matrix_chunks(region.engine, POINTS[:3], POINTS[:4], PEAK,
                                                      route_one=one, shared_row=shared))
    want = region.matrix(POINTS[:3], POINTS[:4], depart=PEAK)
    np.testing.assert_array_equal(got.duration_s, want.duration_s)


def test_naive_departure_refused_by_the_low_level_api(region):
    with pytest.raises(ValueError, match="timezone-aware"):
        next(mx.iter_matrix_chunks(region.engine, POINTS[:1], POINTS[:1], datetime(2026, 11, 18, 8)))
