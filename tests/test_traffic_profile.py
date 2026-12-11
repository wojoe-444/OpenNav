"""Traffic-model assumptions (peak / traffic_factor / edge_times) on a tiny synthetic graph.

Fixture geometry (all primary roads, two-way, around lat 40, built directly as numpy
arrays: no parquet, no params.json, no network):

    core cluster (2 x 1 grid of primary edges)                 test road
    (40.01,-75.00)--(40.01,-74.99)
         |               |                                 W <--------> E
    (40.00,-75.00)--(40.00,-74.99)        ~8 km       (40.00,-74.90)  (40.00,-74.89)

The cluster is the only dense area, so the model's "metro core" lands in it, roughly
8 km due west of the test road. The test road is a single two-way pair of directed
edges sharing one geometry, so by construction both directions have the same road class,
length, free-flow time, urban density and distance to the core. The only thing that
differs is heading: the westbound edge heads toward the core ("inbound"), the eastbound
edge heads away ("outbound"). Any difference in their traffic factor is therefore the
tidal-flow term alone.

Params are explicit (never loaded from params.json) and times are fixed naive local
datetimes, so fitting new parameters cannot change what these tests assert. Assertions
are relative (stronger / weaker / equal), not tied to fitted magnitudes.
"""
from __future__ import annotations

import math
from datetime import datetime

import numpy as np
import pytest

from opennav.engine.graph import PRIMARY, RoadGraph, bearing, haversine
from opennav.engine.profile import CostModel, Params

# Fixed local wall-clock times. 2024-01-08 is a Monday, 2024-01-13 a Saturday.
MON_AM = datetime(2024, 1, 8, 8, 0)
MON_PM = datetime(2024, 1, 8, 17, 30)
MON_MIDDAY = datetime(2024, 1, 8, 13, 0)
MON_NIGHT = datetime(2024, 1, 8, 3, 0)
SAT_AM = datetime(2024, 1, 13, 8, 0)
SAT_PM = datetime(2024, 1, 13, 17, 30)

CORE = [  # two-way primary edges forming the dense core cluster
    ((40.00, -75.00), (40.00, -74.99)),
    ((40.01, -75.00), (40.01, -74.99)),
    ((40.00, -75.00), (40.01, -75.00)),
    ((40.00, -74.99), (40.01, -74.99)),
]
# The test road, listed east -> west so the forward edge is the INBOUND (westbound) one.
TEST_ROAD = ((40.00, -74.89), (40.00, -74.90))


def two_way_graph(roads, cls=PRIMARY) -> RoadGraph:
    """Directed graph with a forward and a reverse edge for each (a, b) road."""
    nodes: dict[tuple, int] = {}
    src, dst, geoms = [], [], []
    for a, b in roads:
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
        cls=np.full(n, cls, dtype=np.int64), flags=np.zeros(n, dtype=np.int64),
        speed_limit_kph=np.full(n, 80.0), name_idx=np.full(n, -1), ref_idx=np.full(n, -1),
        seg_idx=np.arange(n) // 2, piece_idx=np.zeros(n, dtype=np.int64),
        forward=np.arange(n) % 2 == 0, geom_off=off, geom=geom,
        bearing_start=bearing(start[:, 0], start[:, 1], end[:, 0], end[:, 1]),
        bearing_end=bearing(end[:, 0], end[:, 1], start[:, 0], start[:, 1]),
    )


def explicit_params(**overrides) -> Params:
    """Every traffic parameter spelled out, so the defaults and params.json do not matter."""
    p = Params(
        am_peak_hour=8.0, pm_peak_hour=17.5, peak_width_h=1.4, am_amplitude=1.0, pm_amplitude=1.1,
        offpeak_level=0.15, weekend_scale=0.4, dir_weight=0.6, urban_radius_m=1500.0,
        urban_gamma=1.0, core_falloff_km=25.0,
    )
    p.class_weight = {"primary": 0.25}
    for k, v in overrides.items():
        setattr(p, k, v)
    return p


class Fixture:
    def __init__(self, **param_overrides):
        self.g = two_way_graph(CORE + [TEST_ROAD])
        self.model = CostModel(self.g, explicit_params(**param_overrides))
        self.inbound = 2 * len(CORE)       # forward edge of the test road: east -> west
        self.outbound = self.inbound + 1   # reverse edge: west -> east

    def delay(self, when: datetime) -> tuple[float, float]:
        """(inbound, outbound) congestion delay, i.e. traffic factor minus one."""
        f = self.model.traffic_factor(when)
        return f[self.inbound] - 1.0, f[self.outbound] - 1.0


@pytest.fixture()
def fx() -> Fixture:
    return Fixture()


def test_fixture_directions_are_symmetric_except_heading(fx):
    g, m = fx.g, fx.model
    i, o = fx.inbound, fx.outbound
    # same road, opposite headings
    assert g.cls[i] == g.cls[o]
    assert g.length_m[i] == pytest.approx(g.length_m[o])
    assert m.free_time[i] == pytest.approx(m.free_time[o])
    assert m.urban()[i] == pytest.approx(m.urban()[o])
    assert 0.0 < m.urban()[i] < 1.0   # in the metro, but not as dense as the core cluster
    # the core is west of the test road, so westbound is toward it
    core_lat, core_lon = m.core
    mid_lon = float(np.mean(g.geom[g.geom_off[i]:g.geom_off[i + 1], 1]))
    assert core_lon < mid_lon
    assert g.geom[g.geom_off[i + 1] - 1, 1] < g.geom[g.geom_off[i], 1]       # inbound moves west
    assert g.geom[g.geom_off[o + 1] - 1, 1] > g.geom[g.geom_off[o], 1]       # outbound moves east


def test_morning_peak_is_worse_inbound_evening_peak_worse_outbound(fx):
    am_in, am_out = fx.delay(MON_AM)
    pm_in, pm_out = fx.delay(MON_PM)
    assert am_in > am_out > 0.0
    assert pm_out > pm_in > 0.0


def test_peaks_have_larger_delays_than_off_peak(fx):
    am = fx.delay(MON_AM)
    pm = fx.delay(MON_PM)
    for quiet in (fx.delay(MON_MIDDAY), fx.delay(MON_NIGHT)):
        # off-peak in either direction is below the peak in either direction
        assert max(quiet) < min(am)
        assert max(quiet) < min(pm)


def test_weekend_peaks_are_lower_than_weekday_peaks(fx):
    assert fx.model.p.weekend_scale < 1.0
    for weekday, weekend in ((MON_AM, SAT_AM), (MON_PM, SAT_PM)):
        for wd, we in zip(fx.delay(weekday), fx.delay(weekend)):
            assert 0.0 < we < wd
    # the weekend still keeps the tidal pattern, just weaker
    sat_am_in, sat_am_out = fx.delay(SAT_AM)
    sat_pm_in, sat_pm_out = fx.delay(SAT_PM)
    assert sat_am_in > sat_am_out
    assert sat_pm_out > sat_pm_in


def test_weekend_scale_one_removes_the_weekend_discount():
    f = Fixture(weekend_scale=1.0)
    assert f.delay(SAT_AM) == pytest.approx(f.delay(MON_AM))
    assert f.delay(SAT_PM) == pytest.approx(f.delay(MON_PM))


def test_weekend_scale_scales_delays_down_monotonically():
    weak, strong = Fixture(weekend_scale=0.2), Fixture(weekend_scale=0.6)
    for when in (SAT_AM, SAT_PM):
        for w, s in zip(weak.delay(when), strong.delay(when)):
            assert w < s


@pytest.mark.parametrize("when", [MON_AM, MON_PM, MON_MIDDAY, MON_NIGHT, SAT_AM, SAT_PM])
def test_zero_dir_weight_is_direction_neutral(when):
    f = Fixture(dir_weight=0.0)
    inbound, outbound = f.delay(when)
    assert inbound == pytest.approx(outbound)
    assert inbound > 0.0   # still congested at all, just not tidal


def test_dir_weight_controls_direction_asymmetry():
    gaps = []
    for w in (0.0, 0.3, 0.6):
        am_in, am_out = Fixture(dir_weight=w).delay(MON_AM)
        gaps.append(am_in - am_out)
    assert gaps[0] == pytest.approx(0.0)
    assert gaps[0] < gaps[1] < gaps[2]


@pytest.mark.parametrize("dir_weight", [0.0, 0.6, 1.0])
def test_factors_are_finite_and_at_least_one_across_the_week(dir_weight):
    f = Fixture(dir_weight=dir_weight)
    for day in (8, 13):  # Monday, Saturday
        for minutes in range(0, 24 * 60, 15):
            when = datetime(2024, 1, day, minutes // 60, minutes % 60)
            factor = f.model.traffic_factor(when)
            assert factor.shape == (f.g.n_edges,)
            assert np.all(np.isfinite(factor)), when
            assert np.all(factor >= 1.0), (when, factor.min())


def test_peak_levels_are_finite_and_nonnegative(fx):
    for when in (MON_AM, MON_PM, MON_NIGHT, SAT_AM, SAT_PM):
        am, pm = fx.model.peak(when)
        assert math.isfinite(am) and math.isfinite(pm)
        assert am >= 0.0 and pm >= 0.0
    # each peak dominates its own side of the day
    assert fx.model.peak(MON_AM)[0] > fx.model.peak(MON_AM)[1]
    assert fx.model.peak(MON_PM)[1] > fx.model.peak(MON_PM)[0]


def test_traffic_false_returns_free_flow_times(fx):
    free = fx.model.free_time
    for when in (MON_AM, MON_PM, SAT_AM, MON_NIGHT):
        t = fx.model.edge_times(when, traffic=False)
        np.testing.assert_array_equal(t, free)
    # `when` is not even needed without traffic
    np.testing.assert_array_equal(fx.model.edge_times(None, traffic=False), free)


def test_traffic_false_returns_a_copy_not_the_model_array(fx):
    t = fx.model.edge_times(MON_AM, traffic=False)
    before = fx.model.free_time.copy()
    t *= 10.0
    np.testing.assert_array_equal(fx.model.free_time, before)


def test_traffic_times_never_undercut_free_flow_and_follow_the_factor(fx):
    free = fx.model.free_time
    for when in (MON_AM, MON_PM, MON_NIGHT, SAT_AM):
        t = fx.model.edge_times(when, traffic=True)
        assert np.all(np.isfinite(t))
        assert np.all(t >= free)
        np.testing.assert_allclose(t, free * fx.model.traffic_factor(when))
    # the busiest direction really is slower than free flow, and slower than the quiet direction
    t_in, t_out = (fx.model.edge_times(MON_AM)[e] for e in (fx.inbound, fx.outbound))
    assert t_in > t_out > fx.model.free_time[fx.outbound]


def test_zero_class_weight_edges_ignore_traffic():
    f = Fixture()
    f.model.p.class_weight = {"primary": 0.0}
    for when in (MON_AM, MON_PM):
        np.testing.assert_allclose(f.model.traffic_factor(when), 1.0)
