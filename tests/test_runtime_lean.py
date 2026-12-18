"""Lean batch runtime (review WP2): import graph, compact metadata, bounded PathGuard, compact coordinator
storage with all-trips denominators, and the shared two-level OD scheduler. Offline, tiny data."""
from __future__ import annotations

import csv
import ctypes as ct
import json
import os
import random
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
WHEN = datetime(2026, 11, 18, 8, 15, tzinfo=timezone(timedelta(hours=-5)))


# --------------------------------------------------------------------------------------------- fixtures
@pytest.fixture(scope="module")
def pkg(tmp_path_factory):
    pytest.importorskip("pyarrow")
    from opennav.engine.graph import build_graph
    from opennav.engine.profile import Params
    from opennav.tiles import build_tiles
    from opennav.tiles.snap import write_snap_order
    from test_tiles import grid_rows, write_parquet
    d = tmp_path_factory.mktemp("lean")
    rows, _ = grid_rows(random.Random(5), nx=10, ny=8)
    g = build_graph(write_parquet(rows, d / "grid.parquet"), log=lambda *_: None)
    build_tiles(g, d / "pkg", params=Params(), tile_target_edges=25, log=lambda *_: None)
    write_snap_order(g, d / "pkg")
    return d


def _native_library_ok() -> bool:
    from opennav.tiles.native import tile_library_path
    path = tile_library_path()
    if os.environ.get("OPENNAV_TILE_LIBRARY"):
        return True
    try:
        return path.is_file() and hasattr(ct.PyDLL(str(path)), "opennav_tiles_v2_begin_v1")
    except OSError:
        return False


# --------------------------------------------------------------------------------------------- WP2.1
_PROBE = r"""
import json, sys
from datetime import datetime
from opennav.tiles import TileStore
from opennav.tiles.native import NativeTileRouter
from opennav.engine.profile import Params
root, pages = sys.argv[1], sys.argv[2]
router = NativeTileRouter(TileStore(root), Params(), cache_bytes=4_000_000, pages=pages)
when = datetime.fromisoformat("2026-11-18T08:15:00-05:00")
routed = 0
for o, d in [((33.004, -0.012), (33.025, 0.020)), ((33.020, 0.015), (33.003, -0.010)),
             ((33.010, 0.000), (33.012, 0.002))]:
    r = router.route(o, d, when)
    routed += r.distance_m > 0
heavy = sorted({m.split(".")[0] for m in sys.modules} & {"pyarrow", "scipy", "requests"})
print(json.dumps({"v2": router._use_v2, "routed": routed, "heavy": heavy,
                  "build": "opennav.tiles.build" in sys.modules, "stream": "opennav.tiles.stream" in sys.modules}))
"""


def test_native_v2_runtime_never_imports_pyarrow_or_scipy(pkg, tmp_path):
    """Design 8 / review WP2.1: a batch worker that opens a package and routes with the native v2 kernel never
    imports pyarrow or scipy (nor the builders). Checked in a fresh interpreter, after routing."""
    if not _native_library_ok():
        pytest.skip("build native tiled release library first (native/tiles.md)")
    from opennav.engine.profile import Params
    from opennav.tiles import TileStore
    from opennav.tiles.native_pages import prepare_pages
    pages = tmp_path / "pages"
    prepare_pages(TileStore(pkg / "pkg"), pages, Params(), fine_bounds=True, snap_index=True, transit_core=True)
    env = dict(os.environ, PYTHONPATH=str(ROOT) + os.pathsep + os.environ.get("PYTHONPATH", ""))
    p = subprocess.run([sys.executable, "-c", _PROBE, str(pkg / "pkg"), str(pages)], capture_output=True,
                       text=True, env=env, cwd=ROOT, timeout=300)
    assert p.returncode == 0, p.stderr
    got = json.loads(p.stdout.strip().splitlines()[-1])
    assert got == {"v2": True, "routed": 3, "heavy": [], "build": False, "stream": False}


def test_lazy_package_exports_still_resolve():
    import opennav.tiles as T
    from opennav.tiles.build import manifest_hash as from_build
    from opennav.tiles.manifest import manifest_hash
    assert from_build is manifest_hash
    for name in T.__all__:
        assert getattr(T, name) is not None
    assert {"build_tiles", "TileRouter", "PathViolationError"} <= set(dir(T))
    with pytest.raises(AttributeError):
        T.no_such_name  # noqa: B018


# --------------------------------------------------------------------------------------------- WP2.3
def test_tile_table_round_trips_the_manifest_exactly(pkg):
    from opennav.tiles import TileStore
    m = json.loads((pkg / "pkg" / "manifest.json").read_text())
    st = TileStore(pkg / "pkg")
    assert len(st.tiles) == st.n_tiles == len(m["tiles"]) and not st.tiles.extras
    assert [dict(t) for t in st.tiles] == m["tiles"] == [dict(t) for t in st.manifest["tiles"]]
    assert st.tiles[-1] == m["tiles"][-1] and st.tiles[0]["bytes"] == m["tiles"][0]["bytes"]
    assert int(st.tile_bytes.sum()) == sum(t["bytes"] for t in m["tiles"])
    want = np.array([t["extent"] or [np.nan] * 4 for t in m["tiles"]], dtype=np.float64)
    assert np.array_equal(st.extents, want, equal_nan=True)
    import pickle
    assert pickle.loads(pickle.dumps(st.tiles[1])) == m["tiles"][1]   # a row pickles as a plain dict
    # an entry in another shape is kept verbatim
    from opennav.tiles.store import TileTable
    odd = [dict(m["tiles"][0], extra="x"), dict(m["tiles"][1], file="elsewhere/one.otile"),
           dict(m["tiles"][2], extent=[], edges=0), dict(m["tiles"][3], extent=None, proj_lat0=None)]
    tt = TileTable(odd)
    assert [dict(t) for t in tt] == odd and list(tt.extras) == [0] and tt.names == {1: "elsewhere/one.otile"}
    assert tt.bytes[0] == odd[0]["bytes"] and tt.edges[2] == 0         # columns are filled for kept dicts too
    assert np.isnan(tt.extent[2]).all() and np.isnan(tt.extent[3]).all()


def test_store_open_checks_missing_extra_and_size(pkg, tmp_path):
    import shutil
    from opennav.tiles import TileIntegrityError, TileStore
    root = tmp_path / "copy"
    shutil.copytree(pkg / "pkg", root)
    TileStore(root, verify="full")
    (root / "tiles" / "99999.otile").write_bytes(b"x")
    with pytest.raises(TileIntegrityError, match="not listed"):
        TileStore(root)
    (root / "tiles" / "99999.otile").unlink()
    first = root / "tiles" / "00000.otile"
    data = first.read_bytes()
    first.write_bytes(data + b"\0")
    with pytest.raises(TileIntegrityError, match="size"):
        TileStore(root)
    first.unlink()
    with pytest.raises(TileIntegrityError, match="missing"):
        TileStore(root)
    first.write_bytes(bytes([data[0] ^ 1]) + data[1:])
    st = TileStore(root)
    with pytest.raises(TileIntegrityError, match="SHA-256"):
        st.read_bytes(0)


def test_sampling_path_guard_holds_no_tiles_between_checks(pkg):
    from opennav.engine.profile import Params
    from opennav.tiles import TileRouter, TileStore
    from opennav.tiles.allowed import PathGuard
    store = TileStore(pkg / "pkg")
    router = TileRouter(store, Params(), path_check="off")
    route = router.route((33.004, -0.012), (33.025, 0.020), WHEN)
    guard = PathGuard(store, "sample:2")
    for _ in range(5):
        guard(route)
        assert guard._checker is None or (guard._checker.cache.bytes == 0 and len(guard._checker.cache) == 0)
    s = guard.stats()
    assert s["checked"] == 2 and s["tile_reads"] > 0 and s["bytes_read"] > 0 and s["peak_bytes"] > 0
    assert not hasattr(guard._checker, "_x_keys")
    warm = PathGuard(store, "all")       # "all" keeps its (bounded) cache warm between routes
    warm(route)
    assert len(warm._checker.cache) > 0


def test_trip_table_is_compact_and_reads_like_tuples(tmp_path):
    from opennav.measure.workload import read_trips
    p = tmp_path / "t.csv"
    with open(p, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["id", "origin_lat", "origin_lon", "destination_lat", "destination_lon", "departure"])
        for i in range(500):
            w.writerow([f"trip-{i}", 33 + i * 1e-4, -84.0, 34.0, -84.5 - i * 1e-4, "2026-11-18T08:15:00-05:00"])
        w.writerow(["é-bad", "x", "1", "2", "3", "2026-11-18T08:15:00-05:00"])
    t = read_trips(str(p))
    assert len(t) == 501 and t[0] == (0, "trip-0", (33.0, -84.0), (34.0, -84.5), "2026-11-18T08:15:00-05:00")
    assert t[-1][1] == "é-bad" and t[-1][2] is None and t[-1][4].startswith("bad row")
    assert t.task(3) == (3, "", t[3][2], t[3][3], t[3][4]) and t.points(500) == (None, None)
    assert t.nbytes < 100 * len(t)       # tuples were ~400 B a trip
    assert len(read_trips(str(p), limit=7)) == 7


def test_result_denominators_include_failed_and_unreachable_trips():
    """Review WP2.3: failed / unreachable trips (and unparsable rows, at 0 ms) count in the all-trips timing;
    routed-only is reported beside it. A trip a failed worker never returned has no figure."""
    from opennav.measure.workload import ResultTable, _timing
    r = ResultTable(5)
    r.put((0, 100.0, 10.0, "", 4.0, 2.0))
    r.put((1, None, None, "SnapError: no route", 30.0, 20.0))       # unreachable: timed
    r.put((2, 200.0, 20.0, "", 6.0, 4.0))
    r.put((3, None, None, "bad row: x", 0.0, 0.0), untimed=True)   # unparsable: never routed
    # 4: missing (worker failed)
    st = r.status
    assert list(st) == [r.OK, r.ERROR, r.OK, r.UNTIMED, r.MISSING]
    from array import array
    rows = [i for i in range(5) if st[i] != r.MISSING]
    allc = _timing(array("d", (r.cpu_ms[i] for i in rows)))
    okc = _timing(array("d", (r.cpu_ms[i] for i in rows if st[i] == r.OK)))
    assert allc["trips"] == 4 and allc["mean"] == 6.5 and allc["total_s"] == 0.026
    assert okc["trips"] == 2 and okc["mean"] == 3.0


# --------------------------------------------------------------------------------------------- WP2.4
def _points(n, seed=1):
    rng = random.Random(seed)
    pts = [((33.0 + rng.random() * 2, -85 + rng.random() * 2), (33.0 + rng.random() * 2, -85 + rng.random() * 2))
           for _ in range(n)]
    pts[7] = (None, None)
    return pts


def test_od_order_groups_origins_then_sweeps_destinations():
    from opennav.measure.schedule import morton_code, od_order
    pts = _points(400)
    bounds = sorted(morton_code(33.0 + k * 0.25, -84.0) for k in range(8))
    order = od_order(pts, bounds, super_tiles=2)
    assert sorted(order) == list(range(400)) and order[-1] == 7
    import bisect
    cells = [bisect.bisect_right(bounds, morton_code(*pts[i][0])) // 2 for i in order[:-1]]
    assert cells == sorted(cells)                           # supercells in Morton order
    runs: dict[int, list] = {}
    for c, i in zip(cells, order[:-1]):
        runs.setdefault(c, []).append(morton_code(*pts[i][1]))
    for k, (c, codes) in enumerate(sorted(runs.items())):   # destinations swept, alternating direction
        assert codes == sorted(codes, reverse=bool(k % 2))
    assert od_order(pts) == od_order(pts)                   # deterministic without a package too


def test_od_order_default_supercell_and_override(monkeypatch):
    from opennav.measure import schedule
    pts = _points(400)
    bounds = sorted(schedule.morton_code(33.0 + k * 0.01, -84.0) for k in range(600))
    assert schedule.default_super_tiles() == schedule.DEFAULT_SUPER_TILES == 256
    assert schedule.od_order(pts, bounds) == schedule.od_order(pts, bounds, super_tiles=256)
    monkeypatch.setenv("OPENNAV_SUPER_TILES", "32")
    assert schedule.od_order(pts, bounds) == schedule.od_order(pts, bounds, super_tiles=32)
    monkeypatch.setenv("OPENNAV_SUPER_TILES", "0")
    with pytest.raises(ValueError):
        schedule.od_order(pts, bounds)


@pytest.mark.parametrize("workers", [1, 2, 3])
def test_block_scheduler_hands_out_every_trip_once(workers):
    from opennav.measure.schedule import BlockScheduler, od_order, trip_weight
    pts = _points(300)
    w = [trip_weight(o, d) for o, d in pts]
    order = od_order(pts)
    pos = {i: k for k, i in enumerate(order)}
    s = BlockScheduler(order, workers, chunk=20, weights=w)
    assert 2 * workers <= len(s.blocks) <= 32
    seen = []
    while True:
        got = [s.next(0) for _ in range(4)] + [s.next(v) for v in range(1, workers)]   # worker 0 is fast
        got = [g for g in got if g]
        if not got:
            break
        for g in got:
            assert 1 <= len(g) <= 20
            assert [pos[i] for i in g] == list(range(pos[g[0]], pos[g[0]] + len(g)))   # contiguous in order
            seen.extend(g)
    assert sorted(seen) == list(range(300))
    assert sum(r["trips"] for r in s.log.values()) == 300
    assert sum(r["est_weight"] for r in s.log.values()) == pytest.approx(sum(w))
    if workers > 1:
        assert s.log[0]["stolen"] > 0


@pytest.mark.parametrize("n,chunk,workers", [(300, 20, 2), (97, 5, 3), (9, 3, 4), (8, 1, 2)])
def test_a_survivor_drains_the_work_of_workers_that_died(n, chunk, workers):
    """Workers 1.. take one piece each and die without reporting (#125): worker 0 must get every other trip,
    including the last trip of each dead worker's current block."""
    from opennav.measure.schedule import BlockScheduler, od_order, trip_weight
    pts = _points(n)
    s = BlockScheduler(od_order(pts), workers, chunk=chunk, weights=[trip_weight(o, d) for o, d in pts])
    lost = [i for v in range(1, workers) for i in (s.next(v) or [])]
    got = []
    while (c := s.next(0)) is not None:
        got += c
    assert sorted(got + lost) == list(range(n))


def test_block_pieces_are_weight_capped_and_guided():
    from opennav.measure.schedule import plan_pieces
    w = [1.0] * 100 + [20.0] * 10            # ten long trips at the end
    pieces = plan_pieces(list(range(110)), 10, w, workers=1)
    assert [i for p in pieces for i in p] == list(range(110))
    mean = sum(w) / len(w)
    assert all(len(p) == 1 or sum(w[i] for i in p) <= 10 * mean for p in pieces)
    assert len(pieces[-1]) == 1 and max(len(p) for p in pieces) == 10


def test_batch_od_order_is_bitwise_identical_to_input_order(pkg):
    from opennav.engine.profile import Params
    from opennav.tiles.batch import digest, route_trips
    rng = random.Random(9)
    trips = [((33.0 + rng.uniform(0, 0.028), -0.018 + rng.uniform(0, 0.036)),
              (33.0 + rng.uniform(0, 0.028), -0.018 + rng.uniform(0, 0.036)), WHEN.isoformat(), True)
             for _ in range(24)]
    base = route_trips(pkg / "pkg", trips, native=False, workers=1, order="input", chunk=5, params=Params())
    od = route_trips(pkg / "pkg", trips, native=False, workers=2, chunk=5, params=Params())
    assert digest(od) == digest(base) and any(r["status"] == "ok" for r in od)
