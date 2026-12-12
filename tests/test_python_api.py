"""The notebook-facing Python API (opennav.open / Region.route), fully offline.

Uses the synthetic grid from test_engine saved as a real region graph in a temporary data
dir; every test runs with sockets denied and Overture downloads made to fail loudly.
"""
from __future__ import annotations

import json
import socket
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

import opennav as nav
from opennav import api
from opennav.data import overture, regions as regions_mod
from opennav.engine import _LOADED, Engine
from opennav.providers.opennav_local import OpenNavProvider
from test_engine import S, network

NY = ZoneInfo("America/New_York")
WHEN = datetime(2026, 11, 18, 8, 0, tzinfo=NY)  # a Wednesday morning peak
ORIGIN = (S * 0.5, 0.0001)
DEST = (0.0002, 2 * S - 0.0005)
BBOX = (-0.01, -0.01, 0.03, 0.02)  # (west, south, east, north) around the grid


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    """No sockets, no Overture fetches, a private data dir and a synthetic 'testville' region."""
    def deny(*a, **k):
        raise AssertionError("network access attempted")
    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket, "create_connection", deny)
    monkeypatch.setattr(overture, "fetch_segments", deny)
    monkeypatch.setenv("OPENNAV_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setitem(regions_mod.REGIONS, "testville", BBOX)
    monkeypatch.setitem(regions_mod.REGIONS, "emptyville", BBOX)
    yield
    _LOADED.pop("testville", None)
    _LOADED.pop("emptyville", None)


@pytest.fixture()
def built(tmp_path):
    """Write the synthetic graph where `opennav data build` would have put it."""
    d = regions_mod.region_dir("testville")
    d.mkdir(parents=True)
    network(tmp_path).save(d / "graph.pkl")
    return d


@pytest.fixture()
def region(built):
    return nav.open("testville")


# ---- coordinates

@pytest.mark.parametrize("value", [(33.75, -84.39), [33.75, -84.39], "33.75,-84.39", " 33.75 , -84.39 ",
                                   {"lat": 33.75, "lon": -84.39}, {"lat": 33.75, "lng": -84.39},
                                   nav.LatLon(33.75, -84.39)])
def test_latlon_accepts_typed_inputs(value):
    assert nav.LatLon.parse(value) == nav.LatLon(33.75, -84.39)


@pytest.mark.parametrize("value", [(91, 0), (0, 181), (float("nan"), 0), (0, float("inf")), "1,2,3",
                                   "a,b", (1,), None, {"lat": 1}, ("x", 2)])
def test_latlon_rejects_bad_inputs(value):
    with pytest.raises(ValueError):
        nav.LatLon.parse(value)


# ---- loading

def test_open_never_downloads_missing_region():
    with pytest.raises(nav.RegionNotAvailable, match=r"opennav data build --region emptyville"):
        nav.open("emptyville")
    assert "emptyville" not in _LOADED
    assert nav.regions()["emptyville"] is False


def test_open_unknown_region():
    with pytest.raises(KeyError, match="configured regions"):
        nav.open("atlantis")


def test_open_loads_local_graph_once(region):
    assert nav.regions()["testville"] is True
    assert region.name == "testville" and region.timezone == "America/New_York"
    again = nav.open("testville")
    assert again.engine is region.engine  # the per-process engine cache is reused
    assert "testville" in repr(region) and "edges" in repr(region)


def test_lazy_exports():
    assert nav.open is api.open and nav.Region is api.Region
    with pytest.raises(AttributeError):
        nav.no_such_thing  # noqa: B018


# ---- routing

def test_route_readable_output(region):
    trip = region.route(ORIGIN, DEST, depart=WHEN)
    assert trip.minutes == pytest.approx(trip.result.best.duration_s / 60)
    assert trip.minutes >= trip.free_flow_minutes > 0
    assert trip.delay_minutes == pytest.approx(trip.minutes - trip.free_flow_minutes)
    assert trip.distance_m > 0 and trip.miles == pytest.approx(trip.distance_m / 1609.344)
    assert trip.km == pytest.approx(trip.distance_m / 1000)
    assert trip.steps and trip.steps[0].maneuver == "DEPART"
    assert "Main St" in trip.summary or "US-41" in trip.summary
    assert trip.departure == WHEN and trip.origin == nav.LatLon(*ORIGIN)
    text = str(trip)
    assert "Directions:" in text and "min" in text
    assert trip.text(steps=False).count("Directions:") == 0
    assert repr(trip).startswith("<Trip ") and "<pre>" in trip._repr_html_()
    for opt in trip.alternatives:
        assert opt.rank >= 1 and opt.minutes >= trip.minutes


def test_route_matches_local_provider(region):
    """The API is a thin layer: same engine, same answer as the provider the CLI uses."""
    trip = region.route(ORIGIN, DEST, depart=WHEN)
    ref = OpenNavProvider().route_points(region.engine, nav.RouteRequest("x", "y", departure=WHEN), ORIGIN, DEST)
    assert [r.duration_s for r in trip.result.routes] == [r.duration_s for r in ref.routes]
    assert [r.distance_m for r in trip.result.routes] == [r.distance_m for r in ref.routes]
    assert [s.instruction for s in trip.steps] == [s.instruction for s in ref.best.steps]


def test_geojson(region):
    trip = region.route(nav.LatLon(*ORIGIN), f"{DEST[0]},{DEST[1]}", depart=WHEN)
    gj = trip.geojson()
    assert gj["type"] == "FeatureCollection" and len(gj["features"]) == len(trip.options)
    best = gj["features"][0]
    assert best["properties"]["role"] == "best" and best["properties"]["minutes"] == round(trip.minutes, 2)
    lon, lat = best["geometry"]["coordinates"][0]
    assert (lat, lon) == trip.geometry[0]
    assert BBOX[0] <= lon <= BBOX[2] and BBOX[1] <= lat <= BBOX[3]
    json.dumps(gj)  # serializable
    json.dumps(trip.to_dict())


def test_trip_map_wraps_show_map(region, tmp_path):
    from opennav.render import RouteMap, to_html
    trip = region.route(ORIGIN, DEST, depart=WHEN)
    m = trip.map()
    assert isinstance(m, RouteMap) and m.height == 560
    assert m.html == to_html(trip.result)  # same page as render.show_map / to_html
    assert m.html.count('"rank":') == len(trip.options)  # every route is drawn
    frame = m._repr_html_()
    assert '<iframe ' in frame and 'sandbox="allow-scripts"' in frame and 'srcdoc=' in frame
    assert "https://" not in m.html
    custom = trip.map(height=300, title="Commute", attribution="My roads")
    assert custom.height == 300 and "<title>Commute</title>" in custom.html and "My roads" in custom.html
    assert custom.html == to_html(trip.result, title="Commute", attribution="My roads")
    saved = custom.save(tmp_path / "trip.html")
    assert saved.read_text(encoding="ascii") == custom.html
    with pytest.raises(ValueError, match="height"):
        trip.map(height=100)
    with pytest.raises(TypeError):
        trip.map(300)  # options are keyword-only


def test_no_alternatives(region):
    trip = region.route(ORIGIN, DEST, depart=WHEN, alternatives=False)
    assert trip.alternatives == [] and len(trip.options) == 1


def test_departure_forms(region):
    naive = region.route(ORIGIN, DEST, depart=datetime(2026, 11, 18, 8, 0))
    assert naive.departure == WHEN and naive.departure.tzinfo is not None
    iso = region.route(ORIGIN, DEST, depart="2026-11-18T08:00")
    assert iso.departure == WHEN and iso.minutes == naive.minutes
    spec = region.departure("wed 08:00")
    assert spec.weekday() == 2 and (spec.hour, spec.minute) == (8, 0)
    assert region.departure(None).tzinfo is not None and region.departure("now").tzinfo is not None
    night = region.route(ORIGIN, DEST, depart="2026-11-18T03:00")
    assert night.minutes <= naive.minutes  # the time-of-day model is applied
    with pytest.raises(TypeError):
        region.departure(8)


def test_address_inputs_use_local_geocoder(built):
    class Stub:
        def __init__(self):
            self.seen = []

        def geocode(self, text):
            self.seen.append(text)
            return {"1 First Ave": ORIGIN, "9 Main St": DEST}.get(text)

    stub = Stub()
    region = nav.open("testville")
    region._geocoder = stub
    trip = region.route("1 First Ave", "9 Main St", depart=WHEN)
    assert stub.seen == ["1 First Ave", "9 Main St"]
    assert trip.origin == nav.LatLon(*ORIGIN) and trip.result.request.origin == "1 First Ave"
    with pytest.raises(LookupError, match="pass a \\(lat, lon\\)"):
        region.route("404 Nowhere Rd", DEST, depart=WHEN)


def test_default_geocoder_is_region_scoped_and_offline(region):
    # No addresses.parquet for testville: a clean miss, not a download.
    with pytest.raises(LookupError):
        region.geocode("10 Main St")
    assert region._geocoder.regions == ["testville"]


def test_outside_region_and_bad_points(region):
    with pytest.raises(ValueError, match="outside region"):
        region.route((33.75, -84.39), DEST, depart=WHEN)
    with pytest.raises(ValueError):
        region.route((95, 0), DEST, depart=WHEN)


def test_region_wraps_existing_engine(built):
    eng = Engine.load("testville")
    custom = nav.Region(eng, "mine", bbox=None, alternatives=0)
    trip = custom.route(ORIGIN, DEST, depart=WHEN)
    assert len(trip.options) == 1 and trip.minutes > 0


def test_stale_graph_without_segments_never_fetches(built):
    import os
    os.utime(built / "graph.pkl", (1, 1))
    assert not nav.regions()["testville"]
    with pytest.raises(nav.RegionNotAvailable):
        nav.open("testville")


def test_traffic_uses_region_wall_time(region):
    utc = "2026-11-18T13:00:00+00:00"
    for value in (utc, datetime.fromisoformat(utc)):
        assert region.departure(value).hour == 8
        assert region.departure(value) == WHEN
