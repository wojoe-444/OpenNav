"""Measurement blind spots (review WP4.2): physical reads, bounds, state limits, all-trips denominators, the
index and path-check ledger lines, the uncached disk benchmark and the stress trips."""
from __future__ import annotations

import csv
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from opennav.measure import cgroup as cg
from opennav.measure.cli import evaluate, per_trip
from opennav.measure.host import device_io, device_io_delta
from opennav.measure.ledger import Ledger, deep_sizeof, register_router

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))


def _meter(**kw):
    base = {"meter": "linux-cgroup-v2", "qualifying": True, "returncode": 0, "timed_out": False,
            "peak_bytes": 300_000_000, "comparable_peak_bytes": 280_000_000, "oom_kills": 0, "limit_problems": [],
            "comparable_source": "anon + file_mapped"}
    base.update(kw)
    return base


def _work(**kw):
    base = {"fatal": [], "not_routed": 0, "trips": 10, "routed": 10, "errors": 0, "workers": 2,
            "error_kinds": {}, "route_wall_s": 4.0, "cpu_ms_per_route": {"mean": 5.0},
            "latency_ms": {"mean": 6.0},
            "router_stats": [{"worker": 0, "route_cpu_s": 0.02, "prepared": {"bound_bytes": 1000}},
                             {"worker": 1, "route_cpu_s": 0.03, "prepared": {"bound_bytes": 1000}}],
            "ledger": {"peak_sum_of_process_peaks": 270_000_000, "peak_lines": {"runtime": 1}}}
    base.update(kw)
    return base


def _ev(meter=None, work=None, **kw):
    return evaluate(meter or _meter(), work or _work(), target_peak=350_000_000, tolerance=0.15, **kw)


# --------------------------------------------------------------------------------------------- io.stat
def test_io_stat_sums_devices(tmp_path):
    (tmp_path / "io.stat").write_text(
        "8:0 rbytes=4096 wbytes=0 rios=1 wios=0 dbytes=0 dios=0\n"
        "259:0 rbytes=1000000 wbytes=8192 rios=10 wios=2 dbytes=0 dios=0\n")
    s = cg.io_stat(tmp_path)
    assert s["rbytes"] == 1_004_096 and s["rios"] == 11 and s["wbytes"] == 8192 and s["devices"] == 2
    (tmp_path / "io.stat").write_text("")
    assert cg.io_stat(tmp_path)["rbytes"] == 0  # no I/O yet is zeros, not "unmeasured"
    (tmp_path / "io.stat").unlink()
    assert cg.io_stat(tmp_path) is None


def test_io_delta_and_rate():
    d = cg.io_delta({"rbytes": 100, "wbytes": 0, "rios": 1, "wios": 0},
                    {"rbytes": 4_000_100, "wbytes": 10, "rios": 41, "wios": 1, "devices": 1}, 2.0)
    assert d["measured"] and d["rbytes"] == 4_000_000 and d["rios"] == 40 and d["read_mb_per_s"] == 2.0
    assert not cg.io_delta(None, {"rbytes": 1}, 1.0)["measured"]


def test_io_within_disk_budget():
    io = {"measured": True, "source": "cgroup v2 io.stat", "rbytes": 40_000_000, "rios": 100}
    ev = _ev(_meter(io=io), disk_read_mb_s=100.0, max_io_fraction=0.5)  # 40 MB over 4 s = 10 MB/s
    c = ev["checks"]["io_within_disk_budget"]
    assert c["ok"] and c["read_mb_per_s"] == 10.0 and c["limit_mb_per_s"] == 50.0
    assert ev["physical_io"]["fraction_of_disk"] == 0.1
    ev = _ev(_meter(io=io), disk_read_mb_s=15.0, max_io_fraction=0.5)
    assert not ev["checks"]["io_within_disk_budget"]["ok"] and not ev["all_checks_ok"]
    # not measured (io controller off): fails closed when the budget is asked for, absent otherwise
    ev = _ev(_meter(io={"measured": False, "reason": "io.stat unreadable"}), disk_read_mb_s=100.0)
    assert not ev["checks"]["io_within_disk_budget"]["ok"]
    assert "io_within_disk_budget" not in _ev()["checks"]


def test_device_io_reads_counters(tmp_path):
    a = device_io(tmp_path)
    if not a.get("measured"):
        pytest.skip(a.get("reason"))
    (tmp_path / "f").write_bytes(b"x" * 10_000)
    d = device_io_delta(a, device_io(tmp_path), 1.0)
    assert d["measured"] and d["read_bytes"] >= 0 and d["write_bytes"] >= 0 and "read_mb_per_s" in d


# ----------------------------------------------------------------------------- bounds and state limit
def test_require_bounds_fails_closed_when_a_worker_dropped_them():
    assert _ev(require_bounds=True)["checks"]["bounds_loaded"]["ok"]
    w = _work()
    w["router_stats"][1]["prepared"]["bound_bytes"] = 0  # QueryPages skipped bounds.bin (over the budget)
    ev = _ev(work=w, require_bounds=True)
    assert not ev["checks"]["bounds_loaded"]["ok"] and not ev["all_checks_ok"]
    assert ev["bounds"]["bound_bytes"] == [1000, 0]
    assert "bounds_loaded" not in _ev(work=w)["checks"]      # reported, not gated, unless asked
    assert _ev(work=w)["bounds"]["loaded"] is False
    w = _work(router_stats=[{"worker": 0, "route_cpu_s": 0.1}])  # an engine without native pages
    assert not _ev(work=w, require_bounds=True)["checks"]["bounds_loaded"]["ok"]


def test_search_limit_errors_fail():
    w = _work(routed=8, errors=2, error_kinds={"SearchLimitError": 1, "NoRouteError": 1})
    ev = _ev(work=w)
    assert not ev["checks"]["state_limit_not_hit"]["ok"] and ev["checks"]["state_limit_not_hit"][
        "search_limit_errors"] == 1
    assert _ev()["checks"]["state_limit_not_hit"]["ok"]


# --------------------------------------------------------------------------------- all-trips per trip
def test_per_trip_uses_all_trips():
    # every trip routed: routed-only figures are the all-trips figures
    assert per_trip(_work())["ok"]
    # failures: from the workers' routing CPU over all trips, not the routed-only mean
    pt = per_trip(_work(routed=5, errors=5))
    assert pt["ok"] and pt["cpu_ms"]["mean"] == 5.0 and pt["routed_only_cpu_ms_mean"] == 5.0
    assert "all trips" in pt["basis"]
    # the workload's own all-trips figure wins, and must cover every trip
    pt = per_trip(_work(routed=5, cpu_ms_all_trips={"mean": 9.0, "trips": 10}))
    assert pt["ok"] and pt["cpu_ms"]["mean"] == 9.0 and pt["basis"] == "all trips (workload)"
    assert not per_trip(_work(routed=5, cpu_ms_per_trip={"mean": 9.0, "trips": 5}))["ok"]
    # nothing to compute it from: fail closed
    w = _work(routed=5, router_stats=[{"worker": 0}])
    ev = _ev(work=w)
    assert not ev["checks"]["all_trips_denominators"]["ok"] and not ev["all_checks_ok"]


# ------------------------------------------------------------------------------------------- ledger
def test_deep_sizeof_counts_nested_objects_once():
    shared = list(range(100))
    a = deep_sizeof({"x": shared, "y": shared})
    b = deep_sizeof({"x": shared})
    assert a > b > sys.getsizeof(shared)
    assert a - b < 200  # the second reference adds a dict slot and a key, not another list


def test_register_router_index_and_path_check_lines(tmp_path):
    (tmp_path / "manifest.json").write_text("{}")
    store = SimpleNamespace(root=tmp_path, tiles=[{"id": i, "edges": 10, "bytes": 100} for i in range(50)])
    prepared = SimpleNamespace(pages=[[i * 10, 10, "ab" * 32] for i in range(50)], snap_entries=None,
                               transit_entries=[None] * 50)
    checker = SimpleNamespace(_x_keys={})
    router = SimpleNamespace(store=store, prepared=prepared, path_guard=SimpleNamespace(_checker=None))
    led = Ledger()
    parts = register_router(led, router)
    assert parts["manifest_excess"] > 0 and parts["native_index"] > 0
    assert led.line("index") == parts["manifest_excess"] + parts["native_index"]
    led.sample()
    assert led.line("path_check") == 0  # no route checked yet
    router.path_guard._checker = checker
    checker._x_keys[3] = set(range(1000))
    led.sample()
    assert led.line("path_check") >= 32 * 1000
    assert register_router(None, router)["native_index"] == parts["native_index"]


# ---------------------------------------------------------------------------------------- benchmarks
@pytest.mark.skipif(sys.platform == "win32", reason="the POSIX path (O_DIRECT / F_NOCACHE)")
def test_diskread_posix(tmp_path):
    from benchmarks import multistate as ms
    f = tmp_path / "d.bin"
    f.write_bytes(bytes(range(256)) * 4096 * 4)   # 4 MiB
    try:
        res = ms.diskread(SimpleNamespace(file=str(f), seed=1, block=65536, n=20))
    except SystemExit as e:  # tmpfs refuses O_DIRECT
        pytest.skip(str(e))
    assert res["reads"] == 20 and res["mb_per_s"] > 0 and res["cache_bypass"] in ("O_DIRECT", "F_NOCACHE")


def test_stress_trips_on_a_grid_with_an_island(tmp_path):
    pytest.importorskip("pyarrow")
    pytest.importorskip("scipy")
    import random

    from benchmarks import multistate as ms
    from opennav.engine.graph import build_graph
    from opennav.engine.profile import Params
    from opennav.tiles import build_tiles
    from test_tiles import grid_rows, seg, write_parquet
    rows, _ = grid_rows(random.Random(11))
    # two-way roads far from the grid and connected to nothing in it: an island component
    island = [seg("isl1", [(0.5, 33.5), (0.502, 33.5)], [("i0", 0), ("i1", 1)], cls="residential"),
              seg("isl2", [(0.502, 33.5), (0.502, 33.502)], [("i1", 0), ("i2", 1)], cls="residential")]
    pqt = write_parquet(rows + island, tmp_path / "g.parquet")
    g = build_graph(pqt, log=lambda *_: None)
    build_tiles(g, tmp_path / "pkg", params=Params(), tile_target_edges=25, log=lambda *_: None)
    out = tmp_path / "stress.csv"
    res = ms.stress(SimpleNamespace(pkg=tmp_path / "pkg", out=out, coast=6, islands=4, edge_share=0.05,
                                    coast_min_km=3000.0, island_min_nodes=2, seed=1,
                                    start="2026-11-16T00:00:00-05:00"))
    assert res["components"] >= 2 and res["island_components"] >= 1
    trips = list(csv.DictReader(open(out, newline="")))
    assert len(trips) == 10 and {t["class"] for t in trips} == {"coast", "island_in", "island_out"}
    assert "note" in res["coast"]  # a grid is narrower than 3,000 km: its longest pairs, labelled
    for t in trips:
        o_isl = abs(float(t["origin_lon"]) - 0.5) < 0.01
        d_isl = abs(float(t["destination_lon"]) - 0.5) < 0.01
        assert {"island_in": (not o_isl and d_isl), "island_out": (o_isl and not d_isl),
                "coast": not (o_isl or d_isl)}[t["class"]]
