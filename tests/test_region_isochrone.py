"""Region.isochrone (opennav.region_isochrone): offline, on the synthetic directed test graph.

The graph from test_engine has a one-way road CF running C (lat S) -> F (lat 0) at lon 2*S, so a
place in its middle can drive south directly but can only be reached directly from the north.
Sockets are denied and Overture fetches fail loudly; the region is loaded from a temporary data dir.
"""
from __future__ import annotations

import json
import socket
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pytest
from shapely.geometry import shape

import opennav as nav
from opennav import region_isochrone as ri
from opennav.data import overture, regions as regions_mod
from opennav.engine import _LOADED
from opennav.engine.profile import CostModel
from opennav.isochrones import isochrones
from test_engine import S, network

NY = ZoneInfo("America/New_York")
WHEN = datetime(2026, 11, 18, 8, 0, tzinfo=NY)  # a Wednesday
BBOX = (-0.01, -0.01, 0.03, 0.02)
MID_CF = (0.005, 2 * S)                          # middle of the one-way road
NORTH = [(0.0065, 2 * S), (0.0075, 2 * S)]       # upstream on CF (behind the place)
SOUTH = [(0.0035, 2 * S), (0.0025, 2 * S)]       # downstream on CF (ahead of the place)


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    def deny(*a, **k):
        raise AssertionError("network access attempted")
    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket, "create_connection", deny)
    monkeypatch.setattr(overture, "fetch_segments", deny)
    monkeypatch.setenv("OPENNAV_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setitem(regions_mod.REGIONS, "testville", BBOX)
    yield
    _LOADED.pop("testville", None)


@pytest.fixture()
def region(tmp_path):
    d = regions_mod.region_dir("testville")
    d.mkdir(parents=True)
    network(tmp_path).save(d / "graph.pkl")
    return nav.open("testville")


@pytest.fixture()
def hourly(monkeypatch):
    """Congestion that grows strongly with the clock hour, so the snapshot time is visible."""
    def factor(self, when):
        return np.full(self.g.n_edges, 1.0 + 2.0 * (when.hour >= 8))
    monkeypatch.setattr(CostModel, "traffic_factor", factor)


# ---- direction on one-way roads

def test_outbound_follows_one_way_direction(region):
    iso = region.isochrone(MID_CF, [0.5, 1], depart=WHEN)
    assert iso.direction == "outbound" and iso.kind == "depart" and iso.depart == WHEN and iso.arrive is None
    assert all(iso.contains(p) for p in SOUTH)
    assert not any(iso.contains(p) for p in NORTH)   # behind the place on a one-way road: only via a long loop


def test_inbound_is_the_reverse_search_not_a_mirror(region):
    iso = region.isochrone(MID_CF, [0.5, 1], depart=WHEN, direction="inbound")
    assert all(iso.contains(p) for p in NORTH)
    assert not any(iso.contains(p) for p in SOUTH)
    # nearer points are in smaller bands
    assert iso.band_of(NORTH[0]) <= iso.band_of(NORTH[1])


def test_arrive_defaults_to_inbound(region):
    iso = region.isochrone(MID_CF, 1, arrive=WHEN)
    assert iso.direction == "inbound" and iso.kind == "arrive" and iso.arrive == WHEN and iso.depart is None
    assert iso.contains(NORTH[0]) and not iso.contains(SOUTH[0])
    out = region.isochrone(MID_CF, 1, arrive=WHEN, direction="outbound")
    assert out.contains(SOUTH[0]) and not out.contains(NORTH[0])


def test_matches_the_shared_isochrone_function(region):
    """depart is a thin wrapper: same engine call, same polygons as opennav.isochrones."""
    iso = region.isochrone(MID_CF, [0.5, 1, 2], depart=WHEN, direction="inbound", traffic=False)
    ref = isochrones([MID_CF], [0.5, 1, 2], WHEN, direction="inbound", traffic=False, engine=region.engine)
    for f in ref["features"]:
        m = f["properties"]["minutes"]
        assert iso.polygon(m).equals(shape(f["geometry"]))


# ---- time semantics

def test_depart_uses_one_snapshot_and_traffic_changes_reach(region, hourly):
    slow = region.isochrone(MID_CF, 2, depart=WHEN)                       # 08:00: factor 3
    fast = region.isochrone(MID_CF, 2, depart=WHEN - timedelta(hours=1))  # 07:00: factor 1
    free = region.isochrone(MID_CF, 2, depart=WHEN, traffic=False)
    assert slow.traffic_times == {2: WHEN}
    assert slow.area_km2(2) < fast.area_km2(2)
    assert fast.polygon(2).equals(free.polygon(2))


def test_arrive_uses_latest_departure_per_band(region, hourly, monkeypatch):
    calls = []
    real = ri.isochrones

    def spy(origins, thresholds, departure, **kw):
        calls.append((list(thresholds), departure))
        return real(origins, thresholds, departure, **kw)
    monkeypatch.setattr(ri, "isochrones", spy)
    arrive = datetime(2026, 11, 18, 8, 1, tzinfo=NY)
    iso = region.isochrone(MID_CF, [0.5, 2], arrive=arrive)
    assert calls == [([0.5], arrive - timedelta(minutes=0.5)), ([2], arrive - timedelta(minutes=2))]
    assert iso.traffic_times == {0.5: datetime(2026, 11, 18, 8, 0, 30, tzinfo=NY),
                                 2: datetime(2026, 11, 18, 7, 59, tzinfo=NY)}
    # the 2-minute band left at 07:59 (free-flowing), the 0.5-minute band at 08:00:30 (congested)
    ref2 = isochrones([MID_CF], [2], arrive - timedelta(minutes=2), direction="inbound", engine=region.engine)
    assert iso.polygon(2).covers(shape(ref2["features"][0]["geometry"]))


def test_arrive_bands_stay_cumulative(region, monkeypatch):
    """A larger band left earlier, in heavier traffic, still contains the smaller bands."""
    def before_eight_is_jammed(self, when):
        return np.full(self.g.n_edges, 4.0 if when.hour < 8 else 1.0)
    monkeypatch.setattr(CostModel, "traffic_factor", before_eight_is_jammed)
    arrive = datetime(2026, 11, 18, 8, 0, 30, tzinfo=NY)
    # 0.5 min leaves 08:00:00 (free flow); 1 min leaves 07:59:30 (4x slower), so on its own it is smaller
    raw1 = isochrones([MID_CF], [1], arrive - timedelta(minutes=1), direction="inbound", engine=region.engine)
    raw05 = isochrones([MID_CF], [0.5], arrive - timedelta(minutes=0.5), direction="inbound", engine=region.engine)
    assert not shape(raw1["features"][0]["geometry"]).covers(shape(raw05["features"][0]["geometry"]))
    iso = region.isochrone(MID_CF, [0.5, 1, 3], arrive=arrive)
    gs = [iso.polygon(m) for m in iso.minutes]
    assert all(g is not None for g in gs)
    for small, big in zip(gs, gs[1:]):
        assert big.buffer(1e-9).covers(small)
    assert iso.polygon(0.5).equals(shape(raw05["features"][0]["geometry"]))


@pytest.mark.parametrize("arrival,expected", [
    ("2026-03-08T03:01:00-04:00", "2026-03-08T01:59:00-05:00"),
    ("2026-11-01T01:01:00-05:00", "2026-11-01T01:59:00-04:00"),
])
def test_arrival_uses_elapsed_minutes_across_clock_changes(region, arrival, expected):
    iso = region.isochrone(MID_CF, 2, arrive=arrival)
    assert iso.traffic_times[2].isoformat() == expected


def test_times_parse_like_route(region):
    iso = region.isochrone(MID_CF, 1, depart="wed 08:00")
    assert iso.time.tzinfo is not None and iso.time.strftime("%a %H:%M") == "Wed 08:00"
    naive = region.isochrone(MID_CF, 1, arrive=datetime(2026, 11, 18, 9, 0))
    assert naive.arrive == datetime(2026, 11, 18, 9, 0, tzinfo=NY)          # naive = region-local


# ---- output

def test_geojson_contract(region):
    iso = region.isochrone(MID_CF, [1, 0.5], arrive=WHEN)
    fc = iso.geojson()
    json.dumps(fc)
    assert fc["type"] == "FeatureCollection" and set(fc) == {"type", "features", "warnings"}
    assert [f["properties"]["minutes"] for f in fc["features"]] == [0.5, 1]
    for f in fc["features"]:
        p = f["properties"]
        assert p["direction"] == "inbound" and p["depart"] is None and p["arrive"] == WHEN.isoformat()
        assert p["traffic"] is True and p["region"] == "testville"
        assert p["traffic_time"] == (WHEN - timedelta(minutes=p["minutes"])).isoformat()
        g = shape(f["geometry"])
        assert g.is_valid and f["geometry"]["type"] in ("Polygon", "MultiPolygon")
        lon, lat = g.centroid.x, g.centroid.y
        assert BBOX[0] <= lon <= BBOX[2] and BBOX[1] <= lat <= BBOX[3]    # [lon, lat] order
    assert any("Approximate" in w for w in fc["warnings"])
    assert any("weekly profile" in w for w in fc["warnings"])
    fc["features"].clear()
    assert iso.geojson()["features"]                                   # a copy, not internal state


def test_readable_output(region):
    iso = region.isochrone(MID_CF, [0.5, 1], depart=WHEN)
    text = str(iso)
    assert "outbound" in text and "leaving" in text and "0.5 min" in text
    assert repr(iso).startswith("<Isochrone outbound depart") and "<pre>" in iso._repr_html_()
    free = region.isochrone(MID_CF, 1, depart=WHEN, traffic=False)
    assert "free flow" in str(free) and not any("weekly profile" in w for w in free.warnings)


# ---- validation

@pytest.mark.parametrize("kwargs, match", [
    (dict(depart=WHEN, arrive=WHEN), "either depart or arrive"),
    (dict(direction="sideways"), "direction"),
    (dict(traffic="yes"), "traffic"),
])
def test_rejects_bad_options(region, kwargs, match):
    with pytest.raises(ValueError, match=match):
        region.isochrone(MID_CF, 1, **kwargs)


@pytest.mark.parametrize("minutes", [0, -5, [], [1, float("nan")], 10_000])
def test_rejects_bad_minutes(region, minutes):
    with pytest.raises(ValueError):
        region.isochrone(MID_CF, minutes, depart=WHEN)


def test_rejects_place_outside_region(region):
    with pytest.raises(ValueError, match="outside region"):
        region.isochrone((1.0, 1.0), 5, depart=WHEN)


def test_unknown_band_lookup(region):
    iso = region.isochrone(MID_CF, 1, depart=WHEN)
    with pytest.raises(KeyError, match="no 2-minute band"):
        iso.polygon(2)
