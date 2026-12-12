"""#81: the opt-in Rust passenger path against the Python oracle on real RoadGraph objects.

Every network is built in-process from synthetic Overture-shaped segments with
`opennav.engine.graph.build_graph` (no downloads, nothing written outside pytest's tmp_path). The
oracle is the production Python engine: `Router.snap`, `Router.search` (with alternatives),
`OpenNavProvider.route_points` (steps, summary, warnings, congestion, geometry) and
`route_summary`. Skips cleanly when the extension is not installed.
"""
from __future__ import annotations

import importlib.util
import math
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from opennav import accel

if not accel.available():
    pytest.skip("Rust extension not installed", allow_module_level=True)
for _mod in ("numpy", "scipy", "pyarrow", "shapely"):
    if importlib.util.find_spec(_mod) is None:
        pytest.skip(f"the Python oracle needs {_mod}", allow_module_level=True)

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [p for p in (str(ROOT), str(ROOT / "tests")) if p not in sys.path]

import numpy as np  # noqa: E402

from opennav.engine.graph import MOTORWAY  # noqa: E402
from opennav.engine.profile import CostModel, Params  # noqa: E402
from opennav.engine.search import Router  # noqa: E402
from opennav.engine.summary import route_summary  # noqa: E402
from opennav.models import RouteRequest  # noqa: E402
from opennav.providers.opennav_local import OpenNavProvider  # noqa: E402
from opennav.passenger import CAPABILITIES, native_engine, supports  # noqa: E402

EST = timezone(timedelta(hours=-5))
WHEN = [datetime(2026, 11, 18, 8, 15, tzinfo=EST), datetime(2026, 11, 22, 3, 0, tzinfo=EST),
        datetime(2026, 11, 18, 17, 30, tzinfo=EST)]
FIXED_NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _exporter():
    path = ROOT / "native" / "tools" / "export_fixtures.py"
    spec = importlib.util.spec_from_file_location("_opennav_export_fixtures_81", path)
    module = importlib.util.module_from_spec(spec)
    before = sys.dont_write_bytecode
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = before
    return module


@pytest.fixture(autouse=True)
def traffic(monkeypatch):
    """Traffic that differs by edge and by hour (as in tests/test_summary.py), so wrong weights show."""
    def factor(self, when):
        scale = 1.0 + 0.9 * (when.hour % 12) / 12.0
        return scale * (1.0 + 0.2 * (np.arange(self.g.n_edges) % 7))
    monkeypatch.setattr(CostModel, "traffic_factor", factor)


def _engine(g, params=None):
    model = CostModel(g, params or Params())
    return SimpleNamespace(graph=g, model=model, router=Router(g, model))


def _city(tmp, seed=11, nx=12, ny=9, ban_share=0.04, motorway_row=True):
    """A jittered grid with a primary US-41 'Main Street', a motorway row and random banned turns."""
    ex = _exporter()
    g, _ = ex.build_grid8x6(tmp, seed=seed, nx=nx, ny=ny)
    if motorway_row:
        for e in range(g.n_edges):
            sid = g.seg_ids[g.seg_idx[e]]
            if sid.startswith("H") and sid.endswith("_1"):
                g.cls[e] = MOTORWAY
    rng = random.Random(seed)
    r0 = Router(g, CostModel(g, Params()))
    pairs = list(zip(r0.t_in.tolist(), r0.t_out.tolist()))
    g.banned = set(rng.sample(pairs, int(len(pairs) * ban_share)))
    return g


def _points(g, n, seed):
    rng = random.Random(seed)
    lat0, lat1 = float(g.node_lat.min()), float(g.node_lat.max())
    lon0, lon1 = float(g.node_lon.min()), float(g.node_lon.max())
    pad = 0.05 * max(lat1 - lat0, lon1 - lon0)
    return [(rng.uniform(lat0 - pad, lat1 + pad), rng.uniform(lon0 - pad, lon1 + pad)) for _ in range(n)]


def _close(a, b, tol=1e-9):
    return math.isclose(a, b, rel_tol=tol, abs_tol=tol)


def _same_snap(a, b):
    assert [e for e, _ in a.edges] == [e for e, _ in b.edges]
    assert all(_close(fa, fb, 1e-12) for (_, fa), (_, fb) in zip(a.edges, b.edges))
    assert _close(a.lat, b.lat, 1e-12) and _close(a.lon, b.lon, 1e-12) and _close(a.dist_m, b.dist_m, 1e-9)


def _compare_search(py, rs, s, t, when, traffic, alternatives, stats):
    want = py.router.search(s, t, when, traffic=traffic, alternatives=alternatives)
    got = rs.router.search(s, t, when, traffic=traffic, alternatives=alternatives)
    assert _close(got[0].cost, want[0].cost), (got[0].cost, want[0].cost)
    if got[0].edges != want[0].edges:
        # an equal-cost tie: both must be legal and cost the optimum
        stats["ties"] += 1
        return False
    assert len(got) == len(want), ([p.edges for p in got], [p.edges for p in want])
    for a, b in zip(got, want):
        assert a.edges == b.edges
        assert _close(a.cost, b.cost) and a.start_frac == b.start_frac and a.end_frac == b.end_frac
        ta, ua = rs.router.path_times(a)
        tb, ub = py.router.path_times(b)
        np.testing.assert_allclose(ta, tb, rtol=1e-12, atol=1e-12)
        np.testing.assert_allclose(ua, ub, rtol=1e-12, atol=1e-12)
    stats["identical"] += 1
    stats["alternatives"] += len(got) - 1
    return True


def _route_dict(eng, o, d, when, alternatives=True):
    provider = OpenNavProvider(traffic_model=True, alternatives=2)
    provider._clock = lambda: when
    req = RouteRequest("o", "d", departure=when, alternatives=alternatives)
    res = provider.route_points(eng, req, o, d)
    out = res.to_dict()
    out.pop("fetched_at", None)
    return out


def _assert_same_result(a, b, path=""):
    """Deep equality with float tolerance (guidance text, warnings, labels must be identical)."""
    if isinstance(a, float) or isinstance(b, float):
        assert _close(float(a), float(b), 1e-9), (path, a, b)
    elif isinstance(a, dict):
        assert a.keys() == b.keys(), path
        for k in a:
            _assert_same_result(a[k], b[k], f"{path}.{k}")
    elif isinstance(a, (list, tuple)):
        assert len(a) == len(b), (path, a, b)
        for i, (x, y) in enumerate(zip(a, b)):
            _assert_same_result(x, y, f"{path}[{i}]")
    else:
        assert a == b, (path, a, b)


# --------------------------------------------------------------------------------------------

def test_capabilities_are_explicit():
    assert supports("snap") and supports("alternatives") and supports("guidance")
    assert not supports("override_weights") and not supports("nonsense")
    assert CAPABILITIES["traffic_weights"] == "python" and CAPABILITIES["best_path"] == "rust"


def test_default_package_never_imports_the_extension():
    import subprocess
    code = ("import sys, opennav, opennav.engine, opennav.providers.opennav_local, opennav.cli; "
            "print('opennav_native' in sys.modules or 'opennav._native' in sys.modules)")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=ROOT, check=True)
    assert out.stdout.strip() == "False"


@pytest.mark.parametrize("seed", [11, 23])
def test_snap_and_search_parity_on_a_city_grid(tmp_path, seed):
    g = _city(tmp_path, seed=seed)
    py = _engine(g)
    rs = native_engine(py)
    pts = _points(g, 60, seed)
    stats = {"identical": 0, "ties": 0, "alternatives": 0, "no_route": 0, "no_road": 0}
    for i in range(0, len(pts) - 1, 2):
        o, d = pts[i], pts[i + 1]
        try:
            s, t = py.router.snap(*o), py.router.snap(*d)
        except ValueError:
            with pytest.raises(ValueError, match="no drivable road"):
                rs.router.snap(*o), rs.router.snap(*d)
            stats["no_road"] += 1
            continue
        s2, t2 = rs.router.snap(*o), rs.router.snap(*d)
        _same_snap(s2, s)
        _same_snap(t2, t)
        for when, traffic in [(WHEN[0], True), (WHEN[1], True), (WHEN[2], True), (None, False)]:
            try:
                py.router.search(s, t, when, traffic=traffic, alternatives=0)
            except ValueError:
                with pytest.raises(ValueError, match="no route"):
                    rs.router.search(s, t, when, traffic=traffic, alternatives=2)
                stats["no_route"] += 1
                continue
            for alts in (0, 2):
                _compare_search(py, rs, s, t, when, traffic, alts, stats)
    print(f"seed {seed}: {stats}")
    assert stats["identical"] >= 200 and stats["alternatives"] > 0
    assert stats["ties"] <= 0.02 * stats["identical"]


def test_highway_snapping_and_allow_highway(tmp_path):
    g = _city(tmp_path, ban_share=0.0)
    py = _engine(g)
    rs = native_engine(py)
    mw = [e for e in range(g.n_edges) if g.cls[e] == MOTORWAY]
    assert mw
    geo = g.edge_geom(mw[0])
    lat, lon = (geo[0] + geo[-1]) / 2
    for allow in (False, True):
        a, b = py.router.snap(lat, lon, allow, k=400), rs.router.snap(lat, lon, allow, k=400)
        _same_snap(b, a)
    assert rs.router.snap(lat, lon, allow_highway=True).edges[0][0] in mw
    assert rs.router.snap(lat, lon, k=400).edges[0][0] not in mw
    # the 64 nearest vertices all lie on the motorway: no drivable road, as in Python
    with pytest.raises(ValueError, match="no drivable road"):
        py.router.snap(lat, lon)
    with pytest.raises(ValueError, match="no drivable road"):
        rs.router.snap(lat, lon)


@pytest.mark.parametrize("builder", ["grid3x2", "chain", "loop", "oneway", "grid8x6"])
def test_full_route_result_parity_on_fixture_networks(tmp_path, builder):
    """Steps, summary, warnings, congestion, geometry and alternates are identical."""
    g, queries = _exporter().BUILDERS[builder](tmp_path)
    py = _engine(g)
    rs = native_engine(py)
    compared = 0
    for _, o, d in queries:
        o, d = (o[1], o[0]), (d[1], d[0])   # builders use (lon, lat) like the segments
        for when in WHEN[:2]:
            try:
                want = _route_dict(py, o, d, when)
            except Exception as e:  # ProviderError: no route / no road
                with pytest.raises(type(e)):
                    _route_dict(rs, o, d, when)
                continue
            got = _route_dict(rs, o, d, when)
            _assert_same_result(got, want)
            assert route_summary(rs, o, d, when) == pytest.approx(route_summary(py, o, d, when), rel=1e-12)
            compared += 1
    assert compared > 0


def test_region_native_trip_matches_python_and_reuses_router():
    from examples.fernbrook import open_demo
    region = open_demo()
    args = ("Old Mill", "Lakeside Hospital")
    assert region._native_engine is None
    for when in ("2026-12-16T08:00", "2026-12-16T12:00"):
        original = region.route(*args, depart=when)
        fast = region.route(*args, depart=when, native=True)
        actual, expected = fast.to_dict(), original.to_dict()
        for result in (actual, expected):
            result.pop("fetched_at", None)  # measured separately for each call
        _assert_same_result(actual, expected)
        cached = region._native_engine
        assert cached is not None
        region.route(*args, depart=when, native=True, alternatives=False)
        assert region._native_engine is cached
    from opennav.overlay import TrafficOverlay
    with pytest.raises(ValueError, match="overlays"):
        region.route(*args, native=True, overlay=TrafficOverlay())


def test_full_route_result_parity_on_city_grid(tmp_path):
    g = _city(tmp_path, seed=5, ban_share=0.03)
    py = _engine(g)
    rs = native_engine(py)
    pts = _points(g, 40, 5)
    compared = 0
    n_routes = 0
    for i in range(0, len(pts) - 1, 2):
        o, d = pts[i], pts[i + 1]
        try:
            want = _route_dict(py, o, d, WHEN[0])
        except Exception:
            continue
        got = _route_dict(rs, o, d, WHEN[0])
        _assert_same_result(got, want)
        compared += 1
        n_routes += len(got["routes"])
    assert compared >= 15 and n_routes > compared  # some trips returned alternates


def test_tiles_give_the_same_best_path(tmp_path):
    g = _city(tmp_path, seed=3)
    py = _engine(g)
    tiles = [int(4 * (g.node_lat[g.src[e]] > np.median(g.node_lat)) + (g.node_lon[g.src[e]] > np.median(g.node_lon)))
             for e in range(g.n_edges)]
    rs = native_engine(py, tiles=tiles)
    plain = native_engine(py)
    pts = _points(g, 40, 3)
    hier = 0
    for i in range(0, len(pts) - 1, 2):
        try:
            s, t = plain.router.snap(*pts[i]), plain.router.snap(*pts[i + 1])
            want = plain.router.search(s, t, WHEN[0], alternatives=0)[0]
        except ValueError:
            continue
        got = rs.router.search(s, t, WHEN[0], alternatives=0)[0]
        assert _close(got.cost, want.cost)
        hier += got.method == "hierarchical"
    assert hier > 0


def test_override_is_refused_and_errors_match(tmp_path):
    g, _ = _exporter().build_oneway(tmp_path)
    py = _engine(g)
    rs = native_engine(py)
    s = rs.router.snap(0.0, 0.0)
    with pytest.raises(NotImplementedError):
        rs.router.search(s, s, None, override=(np.zeros(g.n_edges), np.zeros(len(rs.router.t_in))))
    with pytest.raises(ValueError, match="no drivable road"):
        rs.router.snap(0.0, 0.0, k=0)
    with pytest.raises(ValueError):
        rs.router.snap(float("nan"), 0.0)
    # destination behind the origin on a one-way dead end: same message as the Python router
    o, d = (0.0, 1.8 * 0.01), (0.0, 1.2 * 0.01)
    s, t = rs.router.snap(*o), rs.router.snap(*d)
    with pytest.raises(ValueError, match="no route found"):
        py.router.search(s, t, None, traffic=False)
    with pytest.raises(ValueError, match="no route found"):
        rs.router.search(s, t, None, traffic=False)
