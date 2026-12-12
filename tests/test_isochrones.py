"""Isochrone polygons on synthetic road networks.

No graph, region data, network or paid calls: `opennav.engine.reachability` is replaced by a fake
that streams hand-made (N, 6) segment chunks `[lat1, lon1, s1, lat2, lon2, s2]`, and the engine is a
bounding box. Roads are laid out in metres around an origin and converted to lat/lon.
"""
from __future__ import annotations

import json
import math
import sys
import time
import types
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest
from shapely.geometry import MultiPolygon, Point, Polygon, shape

from opennav import isochrones as iso
from opennav.isochrones import IsochroneError, isochrones

LAT0, LON0 = 33.75, -84.39
KY = 111_132.0
KX = 111_320.0 * math.cos(math.radians(LAT0))
SPEED = 10.0  # m/s along every road
DEP = "2026-11-18T08:00:00-05:00"


def to_ll(x, y):
    return LAT0 + np.asarray(y) / KY, LON0 + np.asarray(x) / KX


def seg(x1, y1, x2, y2, t0=0.0, v=SPEED):
    """Segments (N, 6) between metre coordinates; time grows with distance from `t0` at speed `v`
    along each polyline given as one segment per row (cumulative time handled by the caller)."""
    x1, y1, x2, y2 = (np.atleast_1d(np.asarray(a, dtype=float)) for a in (x1, y1, x2, y2))
    d = np.hypot(x2 - x1, y2 - y1)
    la1, lo1 = to_ll(x1, y1)
    la2, lo2 = to_ll(x2, y2)
    return np.column_stack([la1, lo1, np.full_like(d, t0), la2, lo2, np.full_like(d, t0) + d / v])


def polyline(points_m, t0=0.0, step=100.0, v=SPEED):
    """Chunk for a polyline of (x, y) metre points, cut into ~`step` m segments, timed from t0."""
    rows, t = [], t0
    for (xa, ya), (xb, yb) in zip(points_m, points_m[1:]):
        n = max(1, int(round(math.hypot(xb - xa, yb - ya) / step)))
        xs, ys = np.linspace(xa, xb, n + 1), np.linspace(ya, yb, n + 1)
        d = np.hypot(np.diff(xs), np.diff(ys))
        ends = t + np.cumsum(d) / v
        la1, lo1 = to_ll(xs[:-1], ys[:-1])
        la2, lo2 = to_ll(xs[1:], ys[1:])
        rows.append(np.column_stack([la1, lo1, ends - d / v, la2, lo2, ends]))
        t = float(ends[-1])
    return np.vstack(rows)


class FakeEngine:
    """Only what isochrones() reads: the graph's node extent."""

    def __init__(self, half_m=20_000.0):
        la, lo = to_ll([-half_m, half_m], [-half_m, half_m])
        self.graph = types.SimpleNamespace(node_lat=np.array(la), node_lon=np.array(lo))


@pytest.fixture
def fake_reach(monkeypatch):
    """Install a fake reachability module; `network(origin) -> list of chunks` is set per test."""
    calls = []
    state = types.SimpleNamespace(network=lambda origin: [], calls=calls)

    def reachable_edges(engine, origin, departure, max_seconds, *, direction="outbound", traffic=True):
        calls.append(types.SimpleNamespace(engine=engine, origin=tuple(origin), departure=departure,
                                           max_seconds=max_seconds, direction=direction, traffic=traffic))
        yield from state.network(tuple(origin))

    mod = types.ModuleType("opennav.engine.reachability")
    mod.reachable_edges = reachable_edges
    monkeypatch.setitem(sys.modules, "opennav.engine.reachability", mod)
    return state


def lattice(half_m=3_000.0, spacing=300.0, origin_xy=(0.0, 0.0), v=SPEED, step=100.0):
    """A street grid; time = Manhattan distance from the origin / v (so each segment is increasing)."""
    ox, oy = origin_xy
    rows = []
    for c in np.arange(-half_m, half_m + 1, spacing):
        for horizontal in (True, False):
            a = np.arange(-half_m, half_m, step)
            b = a + step
            if horizontal:
                x1, y1, x2, y2 = a + ox, np.full_like(a, c) + oy, b + ox, np.full_like(a, c) + oy
            else:
                x1, y1, x2, y2 = np.full_like(a, c) + ox, a + oy, np.full_like(a, c) + ox, b + oy
            la1, lo1 = to_ll(x1, y1)
            la2, lo2 = to_ll(x2, y2)
            t1 = (np.abs(x1 - ox) + np.abs(y1 - oy)) / v
            t2 = (np.abs(x2 - ox) + np.abs(y2 - oy)) / v
            s = np.column_stack([la1, lo1, t1, la2, lo2, t2])
            flip = s[:, 2] > s[:, 5]
            s[flip] = s[flip][:, [3, 4, 5, 0, 1, 2]]
            rows.append(s)
    return np.vstack(rows)


def serve(fake_reach, chunks_by_origin):
    """chunks_by_origin: {(lat, lon): [chunk, ...]} or a callable."""
    fake_reach.network = chunks_by_origin if callable(chunks_by_origin) else (lambda o: chunks_by_origin[o])


def area_m2(feature):
    g = shape(feature["geometry"])
    ys = np.asarray(g.centroid.y)
    return g.area * KY * KY * math.cos(math.radians(float(ys)))


def by(fc, **match):
    return [f for f in fc["features"] if all(f["properties"][k] == v for k, v in match.items())]


O0 = (LAT0, LON0)
O1 = tuple(float(v) for v in (to_ll(0, 0)[0] + 6_000 / KY, to_ll(0, 0)[1] + 6_000 / KX))  # 6 km north-east


# ----------------------------------------------------------------------------- validation

@pytest.mark.parametrize("kwargs, text", [
    ({"origins": []}, "at least one"),
    ({"origins": [[1, 2, 3]]}, "pair"),
    ({"origins": [["a", 2]]}, "number"),
    ({"origins": [[91, 0]]}, "out of range"),
    ({"origins": [[float("nan"), 0]]}, "finite"),
    ({"origins": [[True, 0]]}, "number"),
    ({"origins": "33.7,-84.4"}, "list"),
    ({"thresholds": []}, "at least one"),
    ({"thresholds": [0]}, "positive"),
    ({"thresholds": [-5]}, "positive"),
    ({"thresholds": [float("inf")]}, "finite"),
    ({"thresholds": ["10"]}, "number"),
    ({"thresholds": [1000]}, "not supported"),
    ({"thresholds": list(range(1, 40))}, "at most"),
    ({"departure": "2026-11-18T08:00:00"}, "UTC offset"),
    ({"departure": datetime(2026, 11, 18, 8)}, "UTC offset"),
    ({"departure": "tomorrow 8am"}, "ISO 8601"),
    ({"departure": None}, "offset-aware"),
    ({"direction": "sideways"}, "direction"),
    ({"mode": "overlap"}, "mode"),
    ({"profile": "bike"}, "profile"),
    ({"profile": "truck"}, "profile"),
    ({"traffic": "yes"}, "traffic"),
    ({"points": {"type": "FeatureCollection", "features": [
        {"type": "Feature", "geometry": {"type": "LineString", "coordinates": [[0, 0], [1, 1]]}, "properties": {}}]}},
     "Point"),
    ({"points": [[1, 2]]}, "FeatureCollection"),
    ({"points": {"type": "FeatureCollection", "features": [
        {"type": "Feature", "geometry": {"type": "Point", "coordinates": [200, 0]}, "properties": {}}]}},
     "out of range"),
])
def test_validation_rejects_bad_input(fake_reach, kwargs, text):
    args = {"origins": [O0], "thresholds": [10], "departure": DEP, "engine": FakeEngine()}
    args.update(kwargs)
    with pytest.raises(ValueError, match=text):
        isochrones(**args)
    assert fake_reach.calls == []   # rejected before any search work


def test_origin_outside_engine_coverage(fake_reach):
    with pytest.raises(IsochroneError, match="outside"):
        isochrones([[34.9, -84.39]], [10], DEP, engine=FakeEngine())


def test_graph_never_downloaded_or_rebuilt(fake_reach, monkeypatch, tmp_path):
    import opennav.data.regions as regions
    import opennav.engine as engine_mod
    monkeypatch.setattr(engine_mod, "_LOADED", {})
    monkeypatch.setattr(regions, "region_dir", lambda name: tmp_path / name)
    def forbidden(*a, **k):
        raise AssertionError("must not download or rebuild")

    monkeypatch.setattr(engine_mod, "ensure_region", forbidden)
    monkeypatch.setattr(engine_mod, "build_graph", forbidden)
    with pytest.raises(IsochroneError, match="not been built"):
        isochrones([O0], [10], DEP)           # engine=None: Atlanta's graph is "missing" here
    assert fake_reach.calls == []


def test_departure_accepts_string_z_and_datetime(fake_reach):
    serve(fake_reach, lambda o: [lattice(1_000)])
    eng = FakeEngine()
    a = isochrones([O0], [5], "2026-11-18T13:00:00Z", engine=eng)
    b = isochrones([O0], [5], datetime(2026, 11, 18, 8, tzinfo=timezone(timedelta(hours=-5))), engine=eng)
    assert a["features"][0]["properties"]["departure"] == "2026-11-18T13:00:00+00:00"
    assert b["features"][0]["properties"]["departure"] == "2026-11-18T08:00:00-05:00"
    # the wall clock handed to the engine is the one given (offset kept, not converted)
    assert fake_reach.calls[1].departure.hour == 8
    assert fake_reach.calls[0].departure.hour == 13


# ----------------------------------------------------------------------------- contract & shape

def test_contract_properties_and_engine_call(fake_reach):
    serve(fake_reach, lambda o: [lattice(2_000), lattice(2_000)[:50]])
    eng = FakeEngine()
    fc = isochrones([O0], [10, 5, 5.0, 7.5], DEP, direction="inbound", traffic=False, engine=eng)
    assert fc["type"] == "FeatureCollection"
    assert set(fc) == {"type", "features", "warnings", "point_bands"}
    assert fc["point_bands"] == [] and all(isinstance(w, str) for w in fc["warnings"])
    json.dumps(fc)  # plain JSON types
    assert [f["properties"]["minutes"] for f in fc["features"]] == [5, 7.5, 10]   # sorted, de-duplicated
    for f in fc["features"]:
        assert f["properties"] == {"minutes": f["properties"]["minutes"], "origin_index": 0, "mode": "individual",
                                   "direction": "inbound", "departure": DEP, "traffic": False}
        assert f["geometry"]["type"] in ("Polygon", "MultiPolygon")
        g = shape(f["geometry"])
        assert g.is_valid and not g.is_empty
        lon, lat = g.centroid.x, g.centroid.y
        assert abs(lat - LAT0) < 0.1 and abs(lon - LON0) < 0.1       # [lon, lat] order
    assert len(fake_reach.calls) == 1                                # once per origin, not per threshold
    c = fake_reach.calls[0]
    assert c.engine is eng and c.origin == O0 and c.max_seconds == 600.0
    assert c.direction == "inbound" and c.traffic is False
    assert any("Approximate" in w for w in fc["warnings"])


def test_polygons_are_cumulative_and_sized_like_the_reach(fake_reach):
    serve(fake_reach, lambda o: [lattice(4_000, spacing=250)])
    fc = isochrones([O0], [3, 6, 9], DEP, engine=FakeEngine())
    g = {f["properties"]["minutes"]: shape(f["geometry"]) for f in fc["features"]}
    assert g[3].difference(g[6]).area == pytest.approx(0, abs=1e-12)
    assert g[6].difference(g[9]).area == pytest.approx(0, abs=1e-12)
    assert g[3].area < g[6].area < g[9].area
    # 9 minutes = 5.4 km Manhattan, so the 8 km lattice is only partly covered along its diagonals
    minx, miny, maxx, maxy = g[9].bounds
    assert (maxx - minx) * KX == pytest.approx(8_000 + 2 * 75, rel=0.05)
    assert g[9].area * KX * KY < 0.9 * 8_150 * 8_150
    # not a convex hull: the diamond's corner regions are empty
    assert not g[3].covers(Point(LON0 + 1_700 / KX, LAT0 + 1_700 / KY))


def test_hole_is_preserved(fake_reach):
    # A square ring road of side 6 km around an empty interior (a park/lake): the origin is on the ring.
    ring = [(-3000, -3000), (3000, -3000), (3000, 3000), (-3000, 3000), (-3000, -3000)]
    serve(fake_reach, lambda o: [polyline(ring, t0=0.0), polyline(ring[::-1], t0=0.0)])
    fc = isochrones([O0], [30], DEP, engine=FakeEngine())
    (f,) = fc["features"]
    g = shape(f["geometry"])
    assert isinstance(g, Polygon) and len(g.interiors) == 1 and g.is_valid
    assert not g.covers(Point(LON0, LAT0))                      # interior stays a hole
    assert g.covers(Point(LON0 + 3_000 / KX, LAT0))             # the ring road itself is inside
    assert Polygon(g.interiors[0]).area * KX * KY == pytest.approx(5_700 * 5_700, rel=0.1)


def test_disconnected_reach_stays_separate(fake_reach):
    # Two street clusters 6 km apart with no road between them inside the threshold: the second is
    # reached (say by a motorway the model leaves out) 5 minutes in.
    near = lattice(800, spacing=200)
    far = lattice(800, spacing=200)
    far[:, [1, 4]] += 6_000 / KX
    far[:, [2, 5]] = 300.0 + np.minimum(far[:, [2, 5]], 100.0)
    serve(fake_reach, lambda o: [near, far])
    fc = isochrones([O0], [10], DEP, engine=FakeEngine())
    (f,) = fc["features"]
    g = shape(f["geometry"])
    assert isinstance(g, MultiPolygon) and len(g.geoms) == 2
    assert not g.covers(Point(LON0 + 3_000 / KX, LAT0))        # nothing in between


def test_time_limit_is_respected(fake_reach):
    # One long road; only the first 5 minutes (3 km) lie within the threshold.
    serve(fake_reach, lambda o: [polyline([(0, 0), (9_000, 0)])])
    fc = isochrones([O0], [5], DEP, engine=FakeEngine())
    g = shape(fc["features"][0]["geometry"])
    assert g.covers(Point(LON0 + 2_800 / KX, LAT0))
    assert not g.covers(Point(LON0 + 3_600 / KX, LAT0))


def test_partial_segment_uses_interpolated_time(fake_reach):
    # A single 6 km segment taking 10 minutes: at 5 minutes the reach ends halfway.
    s = seg(0, 0, 6_000, 0, v=10.0)
    s[:, 5] = 600.0
    serve(fake_reach, lambda o: [s])
    g = shape(isochrones([O0], [5], DEP, engine=FakeEngine())["features"][0]["geometry"])
    east = g.bounds[2]
    assert (east - LON0) * KX == pytest.approx(3_000, abs=250)


def test_empty_polygons_omitted_and_warned(fake_reach):
    serve(fake_reach, lambda o: [])
    fc = isochrones([O0], [5, 10], DEP, engine=FakeEngine())
    assert fc["features"] == []
    assert any("origin 0" in w and "no polygon" in w for w in fc["warnings"])

    # A far, slow road appears only in the larger threshold: the 5-minute polygon is still produced
    # (origin road) and a threshold with nothing new is not dropped, but an unreachable one would be.
    serve(fake_reach, lambda o: [seg(0, 0, 100, 0)])  # 10 s of road
    fc = isochrones([O0], [1, 5], DEP, engine=FakeEngine())
    assert [f["properties"]["minutes"] for f in fc["features"]] == [1, 5]
    serve(fake_reach, lambda o: [np.column_stack([seg(0, 0, 100, 0)[:, :2], [700.0], seg(0, 0, 100, 0)[:, 3:5], [710.0]])])
    fc = isochrones([O0], [1, 5, 20], DEP, engine=FakeEngine())
    assert [f["properties"]["minutes"] for f in fc["features"]] == [20]    # nothing reached by 1 or 5


def test_malformed_chunks_rejected(fake_reach):
    serve(fake_reach, lambda o: [np.zeros((3, 5))])
    with pytest.raises(IsochroneError, match="N, 6"):
        isochrones([O0], [5], DEP, engine=FakeEngine())


def test_regional_clipping_warning(fake_reach):
    eng = FakeEngine(half_m=3_000)
    # a road that runs into the edge of the graph's coverage inside the threshold
    serve(fake_reach, lambda o: [polyline([(0, 0), (2_990, 0)])])
    fc = isochrones([O0], [5, 10], DEP, engine=eng)
    assert any("clipped" in w and "origin 0" in w for w in fc["warnings"])
    # a small reach in the middle of a big region is not clipped
    serve(fake_reach, lambda o: [polyline([(0, 0), (1_000, 0)])])
    fc = isochrones([O0], [5, 10], DEP, engine=FakeEngine(half_m=20_000))
    assert not any("clipped" in w for w in fc["warnings"])


# ----------------------------------------------------------------------------- aggregation

def two_origin_net(far_m=2_000.0):
    def net(origin):
        ox = 0.0 if origin == O0 else far_m
        return [lattice(1_500, spacing=300, origin_xy=(ox, 0.0))]
    return net


def test_individual_has_one_polygon_per_origin_and_threshold(fake_reach):
    serve(fake_reach, two_origin_net())
    fc = isochrones([O0, (LAT0, LON0 + 2_000 / KX)], [3, 6], DEP, engine=FakeEngine())
    assert [(f["properties"]["origin_index"], f["properties"]["minutes"]) for f in fc["features"]] == \
        [(0, 3), (0, 6), (1, 3), (1, 6)]
    assert len(fake_reach.calls) == 2 and [c.origin for c in fake_reach.calls] == [O0, (LAT0, LON0 + 2_000 / KX)]
    left, right = shape(by(fc, origin_index=0, minutes=6)[0]["geometry"]), shape(by(fc, origin_index=1, minutes=6)[0]["geometry"])
    assert left.centroid.x < right.centroid.x


def test_union_and_intersection(fake_reach):
    o2 = (LAT0, LON0 + 2_000 / KX)
    serve(fake_reach, lambda o: [lattice(2_500, spacing=300, origin_xy=(0.0 if o == O0 else 2_000.0, 0.0))])
    eng = FakeEngine()
    ind = isochrones([O0, o2], [4], DEP, engine=eng)
    uni = isochrones([O0, o2], [4], DEP, mode="union", engine=eng)
    sec = isochrones([O0, o2], [4], DEP, mode="intersection", engine=eng)
    a, b = (shape(f["geometry"]) for f in ind["features"])
    u, i = shape(uni["features"][0]["geometry"]), shape(sec["features"][0]["geometry"])
    assert len(uni["features"]) == len(sec["features"]) == 1
    for r in (uni, sec):
        p = r["features"][0]["properties"]
        assert p["origin_index"] is None and p["minutes"] == 4
    assert p["mode"] == "intersection" and uni["features"][0]["properties"]["mode"] == "union"
    assert u.area >= max(a.area, b.area) and u.area <= a.area + b.area
    assert u.symmetric_difference(a.union(b)).area / u.area < 0.03
    assert i.area <= min(a.area, b.area)
    assert i.symmetric_difference(a.intersection(b)).area / max(i.area, 1e-18) < 0.03
    assert i.area > 0

    # origins too far apart for the reaches to overlap: the intersection is empty and omitted
    far = (LAT0, LON0 + 12_000 / KX)
    serve(fake_reach, lambda o: [lattice(2_000, spacing=300, origin_xy=(0.0 if o == O0 else 12_000.0, 0.0))])
    fc = isochrones([O0, far], [2], DEP, mode="intersection", engine=FakeEngine())
    assert fc["features"] == []


def test_union_and_intersection_with_one_empty_origin(fake_reach):
    serve(fake_reach, lambda o: [lattice(1_000)] if o == O0 else [])
    other = (LAT0 + 0.01, LON0)
    eng = FakeEngine()
    assert len(isochrones([O0, other], [5], DEP, mode="union", engine=eng)["features"]) == 1
    assert isochrones([O0, other], [5], DEP, mode="intersection", engine=eng)["features"] == []


def test_union_bridges_where_individual_cannot(fake_reach):
    # origin 0 reaches the west half, origin 1 the east half of one street; the union is one polygon.
    def net(o):
        return [polyline([(0, 0), (-1_500, 0)])] if o == O0 else [polyline([(0, 0), (1_500, 0)])]
    other = (LAT0, LON0 + 100 / KX)
    serve(fake_reach, net)
    fc = isochrones([O0, other], [10], DEP, mode="union", engine=FakeEngine())
    assert isinstance(shape(fc["features"][0]["geometry"]), Polygon)


# ----------------------------------------------------------------------------- points

def pts(*lonlat):
    return {"type": "FeatureCollection", "features": [
        {"type": "Feature", "properties": {"n": i}, "geometry": {"type": "Point", "coordinates": [lo, la]}}
        for i, (lo, la) in enumerate(lonlat)]}


def test_point_bands_individual_and_combined(fake_reach):
    serve(fake_reach, lambda o: [polyline([(0, 0), (6_000, 0)] if o == O0 else [(0, 0), (-6_000, 0)])])
    o2 = (LAT0, LON0 + 50 / KX)
    points = pts((LON0 + 1_000 / KX, LAT0),     # 100 s east of origin 0 -> within 2 min
                 (LON0 + 3_000 / KX, LAT0),     # ~5 min
                 (LON0 + 5_500 / KX, LAT0),     # ~9 min
                 (LON0 + 5_500 / KX, LAT0 + 4_000 / KY),   # far from any road
                 (LON0 - 1_000 / KX, LAT0))     # only origin 1 reaches it
    eng = FakeEngine()
    fc = isochrones([O0, o2], [2, 6, 10], DEP, points=points, engine=eng)
    bands = {(b["point_index"], b["origin_index"]): b["minutes"] for b in fc["point_bands"]}
    assert len(fc["point_bands"]) == 5 * 2
    assert [(b["point_index"], b["origin_index"]) for b in fc["point_bands"]][:4] == [(0, 0), (0, 1), (1, 0), (1, 1)]
    assert bands[(0, 0)] == 2 and bands[(1, 0)] == 6 and bands[(2, 0)] == 10 and bands[(3, 0)] is None
    assert bands[(4, 0)] is None and bands[(4, 1)] == 2 and bands[(0, 1)] is None

    uni = isochrones([O0, o2], [2, 6, 10], DEP, points=points, mode="union", engine=eng)
    assert [(b["point_index"], b["origin_index"], b["minutes"]) for b in uni["point_bands"]] == \
        [(0, None, 2), (1, None, 6), (2, None, 10), (3, None, None), (4, None, 2)]
    sec = isochrones([O0, o2], [2, 6, 10], DEP, points=points, mode="intersection", engine=eng)
    assert all(b["minutes"] is None for b in sec["point_bands"])      # nothing is reachable from both


def test_point_band_matches_the_polygons_it_reports(fake_reach):
    serve(fake_reach, lambda o: [lattice(3_000, spacing=300)])
    rng = np.random.default_rng(3)
    xy = rng.uniform(-4_000, 4_000, size=(300, 2))
    la, lo = to_ll(xy[:, 0], xy[:, 1])
    fc = isochrones([O0], [2, 4, 6], DEP, points=pts(*zip(lo, la)), engine=FakeEngine())
    polys = {f["properties"]["minutes"]: shape(f["geometry"]) for f in fc["features"]}
    for b, x, y in zip(fc["point_bands"], lo, la):
        pt = Point(x, y)
        want = next((m for m in (2, 4, 6) if polys[m].intersects(pt)), None)
        assert b["minutes"] == want


def test_points_without_polygons_are_null(fake_reach):
    serve(fake_reach, lambda o: [])
    fc = isochrones([O0], [5], DEP, points=pts((LON0, LAT0)), engine=FakeEngine())
    assert fc["point_bands"] == [{"point_index": 0, "origin_index": 0, "minutes": None}]


# ----------------------------------------------------------------------------- scale

def test_large_reach_is_fast_and_does_not_buffer_edges(fake_reach, monkeypatch):
    """~1M edges across a 60 x 60 km network, served in 50k-edge chunks, polygonised in seconds."""
    half = 30_000.0
    rng = np.random.default_rng(1)
    n_chunks, per = 20, 50_000

    def chunks(origin):
        for _ in range(n_chunks):
            x1 = rng.uniform(-half, half, per)
            y1 = rng.uniform(-half, half, per)
            ang = rng.uniform(0, 2 * math.pi, per)
            x2, y2 = x1 + 120 * np.cos(ang), y1 + 120 * np.sin(ang)
            la1, lo1 = to_ll(x1, y1)
            la2, lo2 = to_ll(x2, y2)
            t1 = (np.abs(x1) + np.abs(y1)) / 25.0
            yield np.column_stack([la1, lo1, t1, la2, lo2, t1 + 120 / 25.0])

    serve(fake_reach, chunks)
    import shapely
    real_buffer = shapely.buffer
    calls = []
    monkeypatch.setattr(shapely, "buffer", lambda *a, **k: calls.append(1) or real_buffer(*a, **k))
    eng = FakeEngine(half_m=40_000)
    t0 = time.perf_counter()
    fc = isochrones([O0], [10, 20, 30], DEP, engine=eng)
    elapsed = time.perf_counter() - t0
    assert [f["properties"]["minutes"] for f in fc["features"]] == [10, 20, 30]
    assert all(shape(f["geometry"]).is_valid for f in fc["features"])
    assert not calls
    assert elapsed < 40, f"1M-edge isochrone took {elapsed:.1f}s"
    assert len(fake_reach.calls) == 1


def test_output_is_deterministic(fake_reach):
    serve(fake_reach, lambda o: [lattice(2_000)])
    eng = FakeEngine()
    assert isochrones([O0], [3, 6], DEP, engine=eng) == isochrones([O0], [3, 6], DEP, engine=eng)


def test_exterior_rings_are_counter_clockwise(fake_reach):
    ring = [(-3000, -3000), (3000, -3000), (3000, 3000), (-3000, 3000), (-3000, -3000)]
    serve(fake_reach, lambda o: [polyline(ring)])
    g = shape(isochrones([O0], [60], DEP, engine=FakeEngine())["features"][0]["geometry"])
    assert g.exterior.is_ccw and all(not r.is_ccw for r in g.interiors)
