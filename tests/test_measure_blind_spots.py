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


def test_io_within_disk_budget_at_the_required_throughput():
    # G8: (physical bytes / trip) x target trips/s <= fraction x disk rate. 10 trips, 40 MB whole run.
    io = {"measured": True, "source": "cgroup v2 io.stat", "rbytes": 40_000_000, "rios": 100}
    ev = _ev(_meter(io=io), disk_read_mb_s=300.0, max_io_fraction=0.5)
    c, pio = ev["checks"]["io_within_disk_budget"], ev["physical_io"]
    # 4 MB/trip x 27.78 trips/s = 111.1 MB/s required vs 150 MB/s budget
    assert c["ok"] and c["bytes_per_trip"] == 4_000_000 and c["required_mb_per_s"] == pytest.approx(111.111, abs=1e-3)
    assert c["budget_mb_per_s"] == 150.0 and c["ratio"] == pytest.approx(0.7407, abs=1e-4)
    assert pio["basis"].startswith("whole run")          # no routing-phase reading: the upper bound
    # burst = 40 MB / 4 s = 10 MB/s: context only
    assert pio["burst_mb_per_s"] == 10.0 and pio["burst_fraction_of_disk"] == pytest.approx(0.0333, abs=1e-4)
    # over budget at the target rate
    ev = _ev(_meter(io=io), disk_read_mb_s=200.0, max_io_fraction=0.5)
    assert not ev["checks"]["io_within_disk_budget"]["ok"] and not ev["all_checks_ok"]
    assert "io_within_disk_budget" in ev["gate_evidence"]
    # the target is a parameter: at 20 trips/s, 80 MB/s required <= 100 MB/s
    assert _ev(_meter(io=io), disk_read_mb_s=200.0, target_trips_per_s=20.0)["checks"]["io_within_disk_budget"]["ok"]
    # not measured (io controller off): fails closed when the budget is asked for, absent otherwise
    ev = _ev(_meter(io={"measured": False, "reason": "io.stat unreadable"}), disk_read_mb_s=100.0)
    assert not ev["checks"]["io_within_disk_budget"]["ok"]
    assert "io_within_disk_budget" not in _ev()["checks"]


def test_a_kernel_that_finishes_early_does_not_fail_g8():
    # the CI case: ~487 MB for 100 trips in 1.3 s is a 370 MB/s burst, 0.69 of a 536.6 MB/s disk; at the
    # required 27.8 trips/s it needs 135 MB/s of the 268 MB/s budget
    io = {"measured": True, "source": "cgroup v2 io.stat", "rbytes": 487_000_000, "rios": 4300}
    w = _work(trips=100, routed=100, route_wall_s=1.3)
    ev = _ev(_meter(io=io), w, disk_read_mb_s=536.6)
    c = ev["checks"]["io_within_disk_budget"]
    assert ev["physical_io"]["burst_mb_per_s"] > 0.5 * 536.6     # the old check failed here
    assert c["ok"] and c["ratio"] == pytest.approx(135.278 / 268.3, abs=1e-3)
    # the same bytes over 10x the time: identical verdict, since G8 limits bytes per trip at the target rate
    w10 = _work(trips=100, routed=100, route_wall_s=13.0)
    assert _ev(_meter(io=io), w10, disk_read_mb_s=536.6)["checks"]["io_within_disk_budget"] == {
        **c, "burst_mb_per_s": round(487 / 13.0, 3)}


def test_routing_phase_reads_and_logical_vs_physical():
    rs = {"io": {"rbytes": 100_000_000, "rios": 10}, "t": 2.0}
    st = {"io": {"rbytes": 340_000_000, "rios": 1010}, "t": 6.0}
    r = cg.routing_io(rs, st)
    assert r == {"measured": True, "source": "cgroup v2 io.stat at route start and after the last route",
                 "rbytes": 240_000_000, "rios": 1000, "seconds": 4.0}
    assert not cg.routing_io(None, st)["measured"] and not cg.routing_io(rs, {"t": 1})["measured"]
    io = {"measured": True, "source": "cgroup v2 io.stat", "rbytes": 400_000_000, "rios": 1100, "routing": r}
    w = _work()
    for i, s in enumerate(w["router_stats"]):
        s["file_io_routing"] = {"reads": 50, "bytes": 60_000_000}
        s["prepared"].update(bytes_read=30_000_000 + i, transit_bytes_read=10_000_000)
    pio = _ev(_meter(io=io), w, disk_read_mb_s=1000.0)["physical_io"]
    assert pio["basis"].startswith("routing phase") and pio["bytes_per_trip"] == 24_000_000
    assert pio["routing_read_bytes"] == 240_000_000 and pio["load_read_bytes"] == 160_000_000
    assert pio["logical"]["bytes"] == 120_000_000 and pio["logical"]["page_bytes"] == 80_000_001
    assert pio["physical_over_logical"] == 2.0 and pio["physical_over_page_bytes"] == pytest.approx(3.0, abs=1e-4)
    # an engine without package-file stats (the monolith) has no logical figure
    assert "logical" not in _ev(_meter(io=io))["physical_io"]


def test_route_start_mark_handshake(tmp_path):
    import threading
    from opennav.measure.workload import route_start_mark
    assert route_start_mark({"sync_dir": str(tmp_path)}) is None          # meter does not answer: no wait
    assert route_start_mark({"sync_dir": str(tmp_path), "io_marks": True}, timeout=0.05) == {"acked": False}
    (tmp_path / "route_start.json").unlink()

    def answer():
        while not (tmp_path / "route_start.json").exists():
            pass
        (tmp_path / "route_start.ack").write_text("1")
    t = threading.Thread(target=answer)
    t.start()
    assert route_start_mark({"sync_dir": str(tmp_path), "io_marks": True}) == {"acked": True}
    t.join()


def test_ledger_rule_not_checked_for_the_monolith():
    from opennav.measure.cli import NOT_LEDGER_ACCOUNTED
    w = _work(ledger={"peak_sum_of_process_peaks": 100_000_000, "peak_lines": {"graph": 1}})  # -64 %
    assert not _ev(work=w)["checks"]["ledger_within_tolerance"]["ok"]
    ev = _ev(work=w, ledger_check=NOT_LEDGER_ACCOUNTED["monolith"])
    assert "ledger_within_tolerance" not in ev["checks"] and ev["all_checks_ok"]
    assert ev["ledger_rule"] == {"applied": False, "reason": NOT_LEDGER_ACCOUNTED["monolith"]}
    assert ev["ledger_vs_meter"]["relative_difference"] < -0.6           # still reported
    assert "not a ledger-accounted engine" in ev["gate_evidence"]
    # every other check still applies to it
    assert not _ev(_meter(oom_kills=1), w, ledger_check="x")["all_checks_ok"]
    assert set(NOT_LEDGER_ACCOUNTED) == {"monolith"}                    # G6/G9 engines keep the rule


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
