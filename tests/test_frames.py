"""opennav.frames (#79): optional pandas / Polars / GeoPandas adapters over Region.matrix, iter_matrix and Trip.

Synthetic six-node network and offline guards from test_matrix. Tests that need an optional library
skip when it is not installed; the import-lightness tests always run.
"""
from __future__ import annotations

import math
import subprocess
import sys

import numpy as np
import pytest

from opennav import frames
from opennav import matrix as mx
from opennav.engine import batch_search

from test_engine import S
from test_matrix import NOWHERE, PEAK, POINTS, offline, oneway, region, traffic  # noqa: F401 - fixtures

IDS = [f"p{k}" for k in range(len(POINTS))]


def _pd():
    return pytest.importorskip("pandas")


def _pl():
    return pytest.importorskip("polars")


def _gpd():
    return pytest.importorskip("geopandas")


def _pandas_points(points, ids=None):
    pd = _pd()
    df = pd.DataFrame({"lat": [p[0] for p in points], "lon": [p[1] for p in points]})
    if ids is not None:
        df.index = pd.Index(ids, name="id")
    return df


def _same(a, b):
    return (a is None and b is None) or (isinstance(a, float) and math.isnan(a) and math.isnan(b)) or a == b


# ---- optional and light
def test_import_does_not_load_optional_libraries():
    code = ("import sys, opennav, opennav.frames; "
            "bad = [m for m in ('pandas', 'polars', 'geopandas', 'pyproj') if m in sys.modules]; "
            "print(bad); sys.exit(1 if bad else 0)")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert out.returncode == 0, out.stdout + out.stderr


def test_missing_library_names_the_package(region, monkeypatch):
    monkeypatch.setitem(sys.modules, "polars", None)  # import polars -> ImportError
    m = region.matrix(POINTS[:2], depart=PEAK)
    with pytest.raises(ImportError, match="pip install polars"):
        frames.to_frame(m, backend="polars")


def test_unknown_backend_and_input(region):
    with pytest.raises(ValueError, match="backend"):
        frames.matrix_frame(region, POINTS[:2], depart=PEAK, backend="arrow")
    with pytest.raises(TypeError, match="DataFrame"):
        frames.points_from_frame([(0, 0)])


# ---- matrix -> pandas
def test_pandas_matrix_matches_region_matrix_with_ids_and_duplicates(region):
    pd = _pd()
    origins = POINTS[:4] + [POINTS[1], NOWHERE]                # a duplicate and a no-road origin
    o_ids = ["a", "b", "c", "d", "b", "x"]                      # duplicate IDs are kept, not merged
    dests = [POINTS[5], NOWHERE, POINTS[9], POINTS[5]]
    d_ids = [10, 11, 12, 10]
    df = frames.matrix_frame(region, _pandas_points(origins, o_ids), _pandas_points(dests, d_ids), depart=PEAK)
    m = region.matrix(origins, dests, depart=PEAK)

    assert list(df.columns) == ["origin_index", "destination_index", "origin_id", "destination_id", "status",
                                "distance_m", "duration_s", "error"]
    assert len(df) == 6 * 4
    assert df["origin_index"].tolist() == np.repeat(np.arange(6), 4).tolist()
    assert df["destination_index"].tolist() == np.tile(np.arange(4), 6).tolist()
    assert df["origin_id"].tolist() == np.repeat(o_ids, 4).tolist()
    assert df["destination_id"].tolist() == d_ids * 6
    np.testing.assert_array_equal(df["distance_m"].to_numpy(), m.distance_m.reshape(-1))  # exact, NaN-aware
    np.testing.assert_array_equal(df["duration_s"].to_numpy(), m.duration_s.reshape(-1))
    assert df["status"].astype(str).tolist() == m.status.reshape(-1).tolist()
    assert isinstance(df["status"].dtype, pd.CategoricalDtype)
    for row in df.itertuples():
        assert row.error == m.errors.get((row.origin_index, row.destination_index))
        assert (row.status == "ok") == (not math.isnan(row.duration_s)) == (row.error is None)
    # duplicates: same origin -> identical row values
    a = df[df.origin_index == 1][["distance_m", "duration_s"]].to_numpy()
    b = df[df.origin_index == 4][["distance_m", "duration_s"]].to_numpy()
    np.testing.assert_array_equal(a, b)
    assert set(df[df.origin_id == "x"]["status"]) == {"no_road"}
    assert df.attrs["distance_unit"] == "m" and df.attrs["duration_unit"] == "s"
    assert df.attrs["departure"] == PEAK.isoformat()


def test_plain_lists_and_explicit_ids(region):
    _pd()
    df = frames.matrix_frame(region, POINTS[:3], depart=PEAK)
    assert "origin_id" not in df.columns and len(df) == 9          # square, no IDs given
    df = frames.matrix_frame(region, POINTS[:3], depart=PEAK, origin_ids=["x", "y", "z"])
    assert df["destination_id"].tolist() == ["x", "y", "z"] * 3    # square reuses origin IDs
    with pytest.raises(ValueError, match="origin_ids has 2"):
        frames.matrix_frame(region, POINTS[:3], depart=PEAK, origin_ids=["x", "y"])


def test_unreachable_cells_are_nan_with_status(oneway):
    _pd()
    o, behind, ahead = (0.0, S * 1.5), (0.0, S * 0.5), (0.0, S * 1.8)
    df = frames.matrix_frame(oneway, [o], [behind, ahead], depart=PEAK)
    assert df["status"].astype(str).tolist() == ["unreachable", "ok"]
    assert math.isnan(df.loc[0, "duration_s"]) and "no route found" in df.loc[0, "error"]
    assert df.loc[1, "duration_s"] > 0 and df.loc[1, "error"] is None


def test_custom_columns_and_id_column(region):
    pd = _pd()
    df = pd.DataFrame({"name": ["s1", "s2"], "y": [POINTS[0][0], POINTS[3][0]], "x": [POINTS[0][1], POINTS[3][1]]})
    out = frames.matrix_frame(region, df, depart=PEAK, lat="y", lon="x", id="name")
    assert out["origin_id"].tolist() == ["s1", "s1", "s2", "s2"]
    np.testing.assert_array_equal(out["duration_s"].to_numpy(),
                                  region.matrix([POINTS[0], POINTS[3]], depart=PEAK).duration_s.reshape(-1))
    with pytest.raises(KeyError, match="lat=/lon="):
        frames.matrix_frame(region, df, depart=PEAK)


def test_missing_coordinate_fails_before_routing_and_names_the_row(region, monkeypatch):
    pd = _pd()
    calls = []
    monkeypatch.setattr(batch_search, "shared_origin_summaries", lambda *a: calls.append(1))
    df = pd.DataFrame({"lat": [POINTS[0][0], None], "lon": [POINTS[0][1], POINTS[1][1]]}, index=["ok", "gap"])
    with pytest.raises(ValueError, match=r"origins row 1 \(id 'gap'\): missing coordinate"):
        frames.matrix_frame(region, df, depart=PEAK)
    bad = pd.DataFrame({"lat": ["north"], "lon": [0.0]})
    with pytest.raises(ValueError, match="must be numbers"):
        frames.matrix_frame(region, bad, depart=PEAK)
    out_of_range = pd.DataFrame({"lat": [95.0], "lon": [0.0]})
    with pytest.raises(ValueError, match=r"origins\[0\]"):
        frames.matrix_frame(region, out_of_range, depart=PEAK)
    assert calls == []


# ---- matrix -> Polars
def test_polars_matrix_uses_nulls_and_matches(region):
    pl = _pl()
    origins = POINTS[:3] + [NOWHERE]
    src = pl.DataFrame({"site": ["a", "b", "c", "a"], "lat": [p[0] for p in origins], "lon": [p[1] for p in origins]})
    df = frames.matrix_frame(region, src, POINTS[4:7], depart=PEAK, backend="polars", id="site")
    m = region.matrix(origins, POINTS[4:7], depart=PEAK)
    assert df.columns == ["origin_index", "destination_index", "origin_id", "status", "distance_m",
                          "duration_s", "error"]
    assert df.schema["status"] == pl.Enum(list(mx.STATUSES))
    assert df["origin_id"].to_list() == ["a"] * 3 + ["b"] * 3 + ["c"] * 3 + ["a"] * 3
    ok = m.ok.reshape(-1)
    assert df["duration_s"].is_null().to_list() == (~ok).tolist()
    assert df["duration_s"].is_nan().fill_null(False).sum() == 0          # failures are null, never NaN
    np.testing.assert_array_equal(df["duration_s"].to_numpy()[ok], m.duration_s.reshape(-1)[ok])
    np.testing.assert_array_equal(df["distance_m"].to_numpy()[ok], m.distance_m.reshape(-1)[ok])
    assert df["error"].to_list()[-1] == m.errors[(3, 2)]


def test_polars_input_default_ids_are_row_positions(region):
    pl = _pl()
    src = pl.DataFrame({"lat": [POINTS[0][0], POINTS[2][0]], "lon": [POINTS[0][1], POINTS[2][1]]})
    ids, pts = frames.points_from_frame(src)
    assert ids == [0, 1] and pts == [POINTS[0], POINTS[2]]
    with pytest.raises(TypeError, match="collect"):
        frames.points_from_frame(src.lazy())


# ---- streaming
@pytest.mark.parametrize("backend", ["pandas", "polars"])
def test_streamed_frames_concatenate_to_the_dense_frame(region, backend):
    lib = _pd() if backend == "pandas" else _pl()
    dense = frames.matrix_frame(region, POINTS, depart=PEAK, backend=backend, origin_ids=IDS)
    parts = list(frames.iter_matrix_frames(region, POINTS, depart=PEAK, backend=backend, origin_ids=IDS,
                                           chunk_rows=3))
    assert [len(p) for p in parts] == [3 * len(POINTS)] * 5 + [1 * len(POINTS)]
    whole = lib.concat(parts)
    if backend == "pandas":
        whole = whole.reset_index(drop=True)
        lib.testing.assert_frame_equal(whole, dense, check_categorical=True)
    else:
        assert whole.equals(dense, null_equal=True)


def test_streamed_frames_are_lazy(region, monkeypatch):
    _pd()
    calls = []
    real = batch_search.shared_origin_summaries
    monkeypatch.setattr(batch_search, "shared_origin_summaries", lambda *a: calls.append(1) or real(*a))
    it = frames.iter_matrix_frames(region, POINTS, depart=PEAK, chunk_rows=2)
    assert calls == []
    first = next(it)
    assert len(first) == 2 * len(POINTS) and len(calls) == 2  # only the first chunk was routed
    assert first["origin_index"].max() == 1


def test_streaming_validates_every_input_before_the_first_chunk(region):
    pd = _pd()
    df = pd.DataFrame({"lat": [POINTS[0][0]] * 3 + [None], "lon": [POINTS[0][1]] * 4})
    with pytest.raises(ValueError, match="row 3"):
        frames.iter_matrix_frames(region, df, depart=PEAK, chunk_rows=1)


# ---- GeoPandas
def _gdf(points, crs="EPSG:4326", ids=None):
    gpd = _gpd()
    from shapely.geometry import Point
    g = gpd.GeoDataFrame({"name": ids or list(range(len(points)))},
                         geometry=[Point(lon, lat) for lat, lon in points], crs="EPSG:4326")
    return g if crs == "EPSG:4326" else g.to_crs(crs)


def test_geopandas_input_is_reprojected_to_wgs84(region):
    _gpd()
    pts = POINTS[:4]
    projected = _gdf(pts, crs="EPSG:3857", ids=["w", "x", "y", "z"])
    ids, got = frames.points_from_frame(projected, id="name")
    assert ids == ["w", "x", "y", "z"]
    for (a, b), (c, d) in zip(got, pts):
        assert a == pytest.approx(c, abs=1e-9) and b == pytest.approx(d, abs=1e-9)  # (lat, lon) order
    df = frames.matrix_frame(region, projected, depart=PEAK, id="name")
    np.testing.assert_allclose(df["duration_s"].to_numpy(),
                               region.matrix(got, depart=PEAK).duration_s.reshape(-1), rtol=0, atol=0)


def test_reprojection_refuses_network_enabled_proj(region, monkeypatch):
    _gpd()
    from pyproj import network
    projected = _gdf(POINTS[:2], crs="EPSG:3857")
    local = _gdf(POINTS[:2], crs="EPSG:4326")
    monkeypatch.setattr(network, "is_network_enabled", lambda: True)
    with pytest.raises(ValueError, match="disable PROJ networking"):
        frames.points_from_frame(projected)
    assert frames.points_from_frame(local)[1] == list(POINTS[:2])


def test_geopandas_input_needs_crs_and_points(region):
    gpd = _gpd()
    from shapely.geometry import LineString, Point
    no_crs = gpd.GeoDataFrame({"n": [1]}, geometry=[Point(0, 0)])
    with pytest.raises(ValueError, match="no CRS"):
        frames.points_from_frame(no_crs)
    line = gpd.GeoDataFrame({"n": [1]}, geometry=[LineString([(0, 0), (1, 1)])], crs="EPSG:4326")
    with pytest.raises(ValueError, match="must be a Point"):
        frames.points_from_frame(line)
    empty = gpd.GeoDataFrame({"n": [1, 2]}, geometry=[Point(0, 0), None], crs="EPSG:4326")
    with pytest.raises(ValueError, match="row 1.*missing coordinate"):
        frames.points_from_frame(empty)


def test_geopandas_matrix_output_has_desire_lines_in_wgs84(region):
    gpd = _gpd()
    origins, dests = POINTS[:2], [POINTS[5], NOWHERE]
    g = frames.matrix_frame(region, origins, dests, depart=PEAK, backend="geopandas")
    assert isinstance(g, gpd.GeoDataFrame) and g.crs.equals("EPSG:4326")
    first = list(g.geometry.iloc[1].coords)
    assert first == [(origins[0][1], origins[0][0]), (NOWHERE[1], NOWHERE[0])]  # (lon, lat)
    assert g["status"].astype(str).tolist() == ["ok", "no_road", "ok", "no_road"]
    assert math.isnan(g["duration_s"].iloc[1])
    parts = list(frames.iter_matrix_frames(region, origins, dests, depart=PEAK, backend="geopandas", chunk_rows=1))
    whole = gpd.GeoDataFrame(__import__("pandas").concat(parts, ignore_index=True), crs="EPSG:4326")
    assert len(parts) == 2 and whole.geometry.geom_equals_exact(g.geometry, tolerance=0).all()
    assert all(p.crs.equals("EPSG:4326") for p in parts)


# ---- trips
def _trips(region):
    pairs = [(POINTS[0], POINTS[5]), (POINTS[2], POINTS[9]), (POINTS[0], POINTS[5])]
    return [region.route(o, d, depart=PEAK) for o, d in pairs]


def test_trips_frame_pandas_matches_trip(region):
    pd = _pd()
    trips = _trips(region)
    df = frames.trips_frame(trips + [ValueError("no drivable road near 10,10")], ids=["t1", "t2", "t1", "bad"])
    assert df["id"].tolist() == ["t1", "t2", "t1", "bad"]
    for k, t in enumerate(trips):
        row = df.iloc[k]
        assert row.distance_m == t.distance_m and row.duration_s == t.result.best.duration_s
        assert row.summary == t.summary and row.alternatives == len(t.alternatives)
        assert (row.origin_lat, row.origin_lon) == tuple(t.origin)
        assert row.departure == t.departure
    assert df.iloc[3]["status"] == "no_road" and math.isnan(df.iloc[3]["duration_s"])
    assert df.iloc[3]["error"].startswith("no drivable road")
    assert isinstance(df["departure"].dtype, pd.DatetimeTZDtype)


def test_trips_frame_polars_and_geopandas(region):
    pl, gpd = _pl(), _gpd()
    trips = _trips(region)
    p = frames.trips_frame(trips + ["boom"], backend="polars")
    assert p["duration_s"].to_list()[:3] == [t.result.best.duration_s for t in trips]
    assert p["duration_s"][3] is None and p["status"][3] == "error" and p["error"][3] == "boom"
    assert p.schema["departure"].time_zone == "America/New_York"
    g = frames.trips_frame(trips, backend="geopandas")
    assert g.crs.equals("EPSG:4326")
    assert list(g.geometry.iloc[0].coords) == [(lon, lat) for lat, lon in trips[0].geometry]


def test_route_frame_is_pairwise_and_keeps_failures(oneway):
    pd = _pd()
    o, behind, ahead = (0.0, S * 1.5), (0.0, S * 0.5), (0.0, S * 1.8)
    origins = pd.DataFrame({"lat": [o[0], o[0]], "lon": [o[1], o[1]]}, index=["fwd", "back"])
    dests = pd.DataFrame({"lat": [ahead[0], behind[0]], "lon": [ahead[1], behind[1]]})
    df = frames.route_frame(oneway, origins, dests, depart=PEAK)
    assert df["id"].tolist() == ["fwd", "back"]
    assert df["status"].astype(str).tolist() == ["ok", "unreachable"]
    t = oneway.route(o, ahead, depart=PEAK, alternatives=False)
    assert df.loc[0, "duration_s"] == t.result.best.duration_s
    with pytest.raises(ValueError, match="2 rows but destinations has 1"):
        frames.route_frame(oneway, origins, dests.iloc[:1], depart=PEAK)


def test_tuple_and_mixed_ids_are_kept_as_written(region):
    _pl()
    _pd()
    for ids in ([("depot", 1), ("depot", 2), 7], [("a", "b"), ("a", "c"), ("d", "e")], [3, 1, 3]):
        for backend in ("pandas", "polars"):
            df = frames.matrix_frame(region, POINTS[:3], [POINTS[5]], depart=PEAK, backend=backend, origin_ids=ids)
            assert df["origin_id"].to_list() == ids, (backend, ids)
