"""Ledger, meters and `opennav tiles measure` (docs/measurement.md). Offline; small synthetic data only.

The real cgroup path runs only where OPENNAV_CGROUP_TEST=1 says the job may create cgroups (the Linux CI job
`measure-cgroup`); the Windows Job Object path runs on Windows; everything else runs everywhere.
"""
from __future__ import annotations

import csv
import json
import os
import random
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from opennav.measure import cgroup as cg
from opennav.measure.cli import evaluate
from opennav.measure.ledger import Ledger, activate, arrays_nbytes, deactivate, merge_reports, process_memory
from opennav.measure.workload import read_trips

ROOT = Path(__file__).resolve().parents[1]
CGROUP_E2E = os.environ.get("OPENNAV_CGROUP_TEST") == "1"
# a delegated subtree the test user owns (see .github/workflows/measure.yml); default: the cgroup root
CGROUP_PARENT = os.environ.get("OPENNAV_CGROUP_PARENT")


# ------------------------------------------------------------------------------------------- ledger
def test_ledger_lines_peaks_and_split_at_peak():
    led = Ledger("t")
    led.set("runtime", "p", 100, basis="os")
    led.set("tile_cache", 1, 50)
    led.add("tile_cache", 1, 30)        # 80
    led.set("pages", 2, 40)             # total 220 = peak
    assert led.total == led.peak == 220
    led.set("tile_cache", 1, 10)        # eviction
    led.release("pages", 2)
    assert led.total == 110 and led.peak == 220
    rep = led.report()
    assert rep["peak_lines"] == {"runtime": 100, "tile_cache": 80, "pages": 40}
    assert rep["lines"]["tile_cache"] == {"current": 10, "peak": 80, "basis": "nbytes"}
    assert rep["lines"]["runtime"]["basis"] == "os"
    assert rep["lines"]["pages"]["current"] == 0


def test_ledger_gauges_are_polled_and_released():
    led = Ledger()
    box = {"n": 5}
    led.gauge("snap_index", "x", lambda: box["n"])
    assert led.line("snap_index") == 5
    box["n"] = 70
    led.sample()
    assert led.line("snap_index") == 70 and led.peak == 70
    led.release("snap_index", "x")
    box["n"] = 999
    led.sample()
    assert led.total == 0


def test_merge_reports_sums_process_peaks():
    a, b = Ledger("a"), Ledger("b")
    a.set("runtime", 0, 10, basis="os")
    a.set("tile_cache", 0, 5)
    b.set("runtime", 0, 20, basis="os")
    m = merge_reports([a.report(), b.report()])
    assert m["processes"] == 2 and m["peak_sum_of_process_peaks"] == 35
    assert m["peak_lines"] == {"runtime": 30, "tile_cache": 5}


def test_arrays_nbytes_counts_each_buffer_once():
    np = pytest.importorskip("numpy")

    class Obj:
        pass
    o = Obj()
    o.a = np.zeros(1000)                # 8000
    o.view = o.a[:10]                   # a view of `a`: not counted again
    o.d = {"b": np.zeros(10, np.int32)}  # 40
    o.same = o.a
    o.lst = ["not an array", 3]
    assert arrays_nbytes(o, depth=2) == 8040


def test_process_memory_reports_a_charged_figure():
    pm = process_memory()
    if sys.platform == "darwin":
        pytest.skip("no /proc on macOS")
    assert pm["charged"] > 10_000_000


def test_activate_is_opt_in():
    from opennav.measure.ledger import active_ledger
    deactivate()
    assert active_ledger() is None
    led = activate()
    assert active_ledger() is led
    deactivate()


# ------------------------------------------------------------------------------------------- cgroup (fake fs)
def _fake_cgroup(d: Path, **files):
    d.mkdir(parents=True, exist_ok=True)
    base = {"memory.max": "1000000000", "memory.swap.max": "0", "cpu.max": "200000 100000",
            "cpuset.cpus.effective": "0-1", "memory.peak": "123456789", "memory.current": "100000000",
            "memory.swap.current": "0", "cpu.stat": "usage_usec 5000000\nnr_throttled 3\n",
            "memory.events": "low 0\nhigh 0\nmax 2\noom 0\noom_kill 0\n",
            "memory.stat": "anon 80000000\nfile 30000000\nfile_mapped 5000000\nshmem 0\nkernel 1000000\n"
                           "pgfault 4000\npgmajfault 17\n"}
    base.update(files)
    for k, v in base.items():
        (d / k).write_text(v)
    return d


def test_cgroup_helpers_parse_limits():
    assert cg._cpu_limit("200000 100000") == 2.0 and cg._cpu_limit("max 100000") is None
    assert cg._cpuset_count("0-1,4") == 3 and cg._cpuset_count("") is None
    assert cg._cpuset_first("0-3,8", 2) == "0,1" and cg._cpuset_first("5", 2) is None


def test_cgroup_snapshot_and_limits_check(tmp_path):
    d = _fake_cgroup(tmp_path / "g")
    snap = cg.cgroup_snapshot(d)
    assert snap["memory_peak"] == 123456789 and snap["events"]["max"] == 2
    assert cg.limits_check(snap, 1_000_000_000, 2) == []
    bad = cg.cgroup_snapshot(_fake_cgroup(tmp_path / "b", **{"memory.max": "max", "memory.swap.max": "max",
                                                              "cpu.max": "max 100000", "cpuset.cpus.effective": "0-7"}))
    problems = cg.limits_check(bad, 1_000_000_000, 2)
    assert len(problems) == 3
    assert any("memory.max" in p for p in problems) and any("swap" in p for p in problems)


def test_cgroup_meter_setup_writes_limits_to_a_child_group(tmp_path, monkeypatch):
    parent = _fake_cgroup(tmp_path / "root", **{"cgroup.controllers": "cpuset cpu memory",
                                                 "cgroup.subtree_control": "memory"})
    monkeypatch.setattr(cg, "cgroup_available", lambda: True)
    m = cg.CgroupMeter(350_000_000, 2, parent=parent)
    path = m.setup()
    assert path.parent == parent and path.name.startswith("opennav-measure-")
    assert (path / "memory.max").read_text() == "350000000"
    assert (path / "memory.swap.max").read_text() == "0"
    assert (path / "cpu.max").read_text() == "200000 100000"


def test_cgroup_meter_report_counts_oom_kills_during_the_run(tmp_path):
    m = cg.CgroupMeter(1_000_000_000, 2)
    m.path = _fake_cgroup(tmp_path / "g")
    before = cg.cgroup_snapshot(m.path)
    (m.path / "memory.events").write_text("max 9\noom 1\noom_kill 1\n")
    (m.path / "cpu.stat").write_text("usage_usec 9000000\nnr_throttled 7\n")
    m._t0 = 0.0
    m._sample()
    rep = m._report(before, cg.cgroup_snapshot(m.path), 0, 2.0, False)
    assert rep["oom_kills"] == 1 and rep["cpu_seconds"] == 4.0 and rep["avg_cpus"] == 2.0
    assert rep["cpu_throttled_periods"] == 4 and rep["peak_bytes"] == 123456789
    assert rep["comparable_peak_bytes"] == 80_000_000  # anon at the highest sample
    assert rep["at_max_sample"]["file_mapped"] == 5_000_000  # reported, not compared
    assert rep["qualifying"] is True and rep["limit_problems"] == []
    assert rep["limit_binding"] and rep["limit_reclaim_events"] == 7 and rep["max_sampled_anon"] == 80_000_000
    assert rep["pgmajfault"] == 17 and rep["memory_stat_end"]["pgfault"] == 4000
    assert rep["memory_stat_end"]["workingset_refault_file"] is None  # unreadable is None, never guessed


def test_smaps_rollup_sums_processes(monkeypatch):
    text = "Rss:  2048 kB\nPss:  1024 kB\nPss_Anon:  512 kB\nPss_File:  512 kB\n"
    monkeypatch.setattr(cg, "_read", lambda p: text if str(p).endswith("/1/smaps_rollup") else None)
    out = cg.smaps_rollup(["1", "2"])
    assert out["Pss"] == 1024 * 1024 and out["Rss"] == 2048 * 1024 and out["processes"] == 1
    assert out["unreadable"] == 1


# ------------------------------------------------------------------------------------------- evaluation rules
def _meter(**kw):
    base = {"meter": "linux-cgroup-v2", "qualifying": True, "returncode": 0, "timed_out": False,
            "peak_bytes": 300_000_000, "comparable_peak_bytes": 280_000_000, "oom_kills": 0, "limit_problems": [],
            "comparable_source": "anon + file_mapped"}
    base.update(kw)
    return base


def _work(ledger_peak=270_000_000, **kw):
    base = {"fatal": [], "not_routed": 0, "trips": 10, "routed": 9, "errors": 1, "workers": 2,
            "router_stats": [{"worker": 0, "route_cpu_s": 0.2}, {"worker": 1, "route_cpu_s": 0.3}],
            "ledger": {"peak_sum_of_process_peaks": ledger_peak, "peak_lines": {"runtime": 1}}}
    base.update(kw)
    return base


def test_evaluate_fails_a_binding_cgroup_limit():
    ev = evaluate(_meter(limit_binding=True, limit_reclaim_events=325), _work(), target_peak=350_000_000,
                  tolerance=0.15)
    assert not ev["checks"]["limit_not_binding"]["ok"] and not ev["all_checks_ok"]
    assert "limit_not_binding" in ev["gate_evidence"]
    ev = evaluate(_meter(limit_binding=False, limit_reclaim_events=0), _work(), target_peak=350_000_000,
                  tolerance=0.15)
    assert ev["checks"]["limit_not_binding"]["ok"]


def test_evaluate_pass_on_qualifying_meter():
    ev = evaluate(_meter(), _work(), target_peak=350_000_000, tolerance=0.15)
    assert ev["all_checks_ok"] and ev["qualifying"] and ev["accounting_reliable"]
    assert ev["gate_evidence"].startswith("pass (qualifying")
    assert ev["ledger_vs_meter"]["relative_difference"] == pytest.approx(-10 / 280, abs=1e-4)


def test_evaluate_windows_proxy_never_qualifies():
    m = _meter(meter="windows-job-object", qualifying=False, oom_kills=None, memory_limit_hits=0)
    ev = evaluate(m, _work(), target_peak=None, tolerance=0.15)
    assert ev["all_checks_ok"] and not ev["qualifying"]
    assert "non-qualifying" in ev["gate_evidence"] and "not a gate pass" in ev["gate_evidence"]


@pytest.mark.parametrize("meter,work,failed", [
    (_meter(oom_kills=1), _work(), "no_oom"),
    (_meter(oom_kills=None, memory_limit_hits=3, qualifying=False), _work(), "no_oom"),
    (_meter(peak_bytes=400_000_000), _work(), "peak_within_target"),
    (_meter(), _work(ledger_peak=200_000_000), "ledger_within_tolerance"),
    (_meter(returncode=137), _work(), "completed"),
    (_meter(), _work(not_routed=2), "all_trips_accounted"),
    (_meter(limit_problems=["memory.max is 'max'"]), _work(), "limits_enforced"),
    (_meter(comparable_peak_bytes=None), _work(), "ledger_within_tolerance"),
])
def test_evaluate_counts_each_failure(meter, work, failed):
    ev = evaluate(meter, work, target_peak=350_000_000, tolerance=0.15)
    assert not ev["checks"][failed]["ok"] and not ev["all_checks_ok"] and not ev["qualifying"]
    assert ev["gate_evidence"].startswith("FAIL") and failed in ev["gate_evidence"]


def test_evaluate_uses_the_after_warm_up_reading_when_present():
    # peak is a load transient (ledger -40 %), but after warm-up the ledger agrees within 5 %
    m = _meter(comparable_peak_bytes=450_000_000,
               steady={"comparable_bytes": 280_000_000, "comparable_source": "anon + file_mapped after warm-up"})
    w = _work(steady={"ledger_total": 266_000_000, "processes": 3, "acked": True})
    ev = evaluate(m, w, target_peak=None, tolerance=0.15)
    assert not ev["ledger_vs_meter"]["within"] and ev["ledger_vs_meter_steady"]["within"]
    assert ev["checks"]["ledger_within_tolerance"] == {"ok": True, "relative_difference": -0.05,
                                                       "compared": "after warm-up"}
    w["steady"]["acked"] = False  # the meter never took its reading: fall back to the peak comparison
    ev = evaluate(m, w, target_peak=None, tolerance=0.15)
    assert ev["ledger_vs_meter_steady"] is None and not ev["checks"]["ledger_within_tolerance"]["ok"]


def test_evaluate_without_workload_result_fails():
    ev = evaluate(_meter(returncode=1), None, target_peak=None, tolerance=0.15)
    assert not ev["checks"]["completed"]["ok"] and not ev["all_checks_ok"]


# ------------------------------------------------------------------------------------------- tiles wiring
@pytest.fixture(scope="module")
def grid(tmp_path_factory):
    pytest.importorskip("pyarrow")
    from opennav.engine.graph import build_graph
    from opennav.engine.profile import Params
    from opennav.tiles import build_tiles
    from test_tiles import grid_rows, write_parquet
    d = tmp_path_factory.mktemp("grid")
    rows, _ = grid_rows(random.Random(11))
    pqt = write_parquet(rows, d / "grid.parquet")
    g = build_graph(pqt, log=lambda *_: None)
    build_tiles(g, d / "pkg", params=Params(), tile_target_edges=25, log=lambda *_: None)
    g.save(d / "graph.pkl")
    trips = d / "trips.csv"
    rng = random.Random(3)
    when = datetime(2026, 11, 18, 8, 15, tzinfo=timezone(timedelta(hours=-5)))
    with open(trips, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["id", "origin_lat", "origin_lon", "destination_lat", "destination_lon", "departure"])
        for i in range(12):
            w.writerow([f"t{i}", 33.0 + rng.uniform(0, 0.024), -0.018 + rng.uniform(0, 0.032),
                        33.0 + rng.uniform(0, 0.024), -0.018 + rng.uniform(0, 0.032),
                        (when + timedelta(minutes=i)).isoformat()])
        w.writerow(["bad", "x", "0", "0", "0", when.isoformat()])
    return d


def test_tile_cache_and_router_report_to_the_ledger(grid):
    from opennav.tiles import TileRouter, TileStore
    store = TileStore(grid / "pkg")
    led = Ledger()
    router = TileRouter(store, cache_bytes=2 * max(t["bytes"] for t in store.tiles), ledger=led)
    assert led.line("skeleton") > 0
    trips = [t for t in read_trips(str(grid / "trips.csv")) if t[2] is not None]
    for _, _, o, d, when in trips[:6]:
        try:
            router.route(o, d, datetime.fromisoformat(when))
        except Exception:  # noqa: BLE001 - unreachable pairs are fine here; only accounting is checked
            pass
    rep = led.report()
    assert rep["lines"]["tile_cache"]["peak"] == router.cache.stats["peak_bytes"]
    assert led.line("tile_cache") == router.cache.bytes <= router.cache.max_bytes


def test_native_tile_router_reports_pages_and_overlay(grid, tmp_path):
    import ctypes as ct
    from opennav.tiles import TileStore
    from opennav.tiles.native import NativeTileRouter, tile_library_path
    from opennav.tiles.native_pages import prepare_pages
    lib = tile_library_path()
    if not lib.is_file() or not hasattr(ct.PyDLL(str(lib)), "opennav_tiles_begin_v1"):
        pytest.skip("build the native tile library first (native/tiles.md)")
    store = TileStore(grid / "pkg")
    prepare_pages(store, tmp_path / "pages", fine_bounds=True)
    led = Ledger()
    router = NativeTileRouter(store, pages=tmp_path / "pages", cache_bytes=400_000, ledger=led)
    routed = 0
    for _, _, o, d, when in [t for t in read_trips(str(grid / "trips.csv")) if t[2] is not None]:
        try:
            router.route(o, d, datetime.fromisoformat(when))
            routed += 1
        except Exception:  # noqa: BLE001
            pass
    assert routed
    rep = led.report()["lines"]
    assert rep["pages"]["peak"] == router.peak_page_bytes > 0
    # after a query only the cross-query prepared LRU remains charged
    assert rep["pages"]["current"] == router.prepared.total_resident
    if router.prepared.bound_bytes:
        assert rep["overlay"]["current"] >= router.prepared.bound_bytes


def test_ledger_default_is_off_and_activation_is_picked_up(grid):
    from opennav.tiles import TileRouter, TileStore
    deactivate()
    assert TileRouter(TileStore(grid / "pkg")).ledger is None
    led = activate()
    try:
        r = TileRouter(TileStore(grid / "pkg"))
        assert r.ledger is led and r.cache.ledger is led
    finally:
        deactivate()


def test_read_trips_marks_bad_rows():
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "t.csv"
        p.write_text("id,origin_lat,origin_lon,destination_lat,destination_lon,departure\n"
                     "a,1,2,3,4,2026-01-01T00:00:00Z\n\nb,x,2,3,4,2026-01-01T00:00:00Z\n")
        t = read_trips(str(p))
        assert t[0][2] == (1.0, 2.0) and t[1][2] is None and "bad row" in t[1][4]
        assert len(read_trips(str(p), limit=1)) == 1


# ------------------------------------------------------------------------------------------- end to end
def _measure(tmp_path, *args):
    report = tmp_path / "report.json"
    env = dict(os.environ, PYTHONPATH=str(ROOT))
    p = subprocess.run([sys.executable, "-m", "opennav", "tiles", "measure", *args, "--report", str(report)],
                       capture_output=True, text=True, env=env, cwd=ROOT, timeout=600)
    assert report.exists(), p.stderr
    return p, json.loads(report.read_text())


def _check_common(rep, trips=13):
    w = rep["workload"]
    assert w["trips"] == trips and w["not_routed"] == 0 and w["routed"] + w["errors"] == trips
    assert w["error_kinds"].get("bad row") == 1  # the malformed row is an error, never a route
    assert rep["host"]["commit"] or rep["host"]["version"]
    assert rep["host"]["disk"]["class"] in ("hdd", "ssd", "nvme-ssd", "unknown")
    assert set(rep["checks"]) >= {"completed", "no_oom", "limits_enforced", "all_trips_denominators"}
    # the ledger rule is a check for ledger-accounted engines only (not the monolith: G0 does not include it)
    assert ("ledger_within_tolerance" in rep["checks"]) == (w["engine"] != "monolith")
    assert rep["ledger_rule"]["applied"] == (w["engine"] != "monolith")
    # per-trip figures over every trip, failures and the malformed row included
    assert w["cpu_ms_all_trips"]["trips"] == trips and w["latency_ms_all_trips"]["trips"] == trips
    assert rep["checks"]["all_trips_denominators"]["ok"] and rep["per_trip"]["basis"] == "all trips (workload)"
    led = w["ledger"]
    assert led["processes"] == (1 if w["workers"] == 1 or w.get("worker_mode") == "threads" else w["workers"] + 1)
    assert all("runtime" in r["peak_lines"] for r in led["per_process"])


def test_measure_observe_only_never_passes(grid, tmp_path):
    p, rep = _measure(tmp_path, "--engine", "tiles", "--package", str(grid / "pkg"), "--trips",
                      str(grid / "trips.csv"), "--meter", "none", "--workers", "2", "--chunk", "4",
                      "--output", str(tmp_path / "out.csv"))
    assert p.returncode == 1
    _check_common(rep)
    assert rep["meter"]["meter"] == "observe-only" and not rep["qualifying"]
    assert not rep["checks"]["limits_enforced"]["ok"]
    rows = list(csv.reader(open(tmp_path / "out.csv")))
    assert rows[0] == ["id", "distance_m", "duration_s", "error"] and [r[0] for r in rows[1:]][:2] == ["t0", "t1"]


def test_native_worker_threads_match_processes_bit_for_bit(grid, tmp_path):
    """WP2.2: --worker-mode threads (one process, thread routers, one shared page cache) gives the same output
    bits as one worker and as two worker processes, for every schedule, with per-thread CPU and the process's
    file reads counted once."""
    import ctypes as ct
    from opennav.tiles import TileStore
    from opennav.tiles.native import tile_library_path
    from opennav.tiles.native_pages import prepare_pages
    lib = tile_library_path()
    if not lib.is_file() or not hasattr(ct.PyDLL(str(lib)), "opennav_tiles_v2_begin_v1"):
        pytest.skip("build the native tile library first (native/tiles.md)")
    pages = tmp_path / "pages"
    prepare_pages(TileStore(grid / "pkg"), pages, fine_bounds=True, snap_index=True, transit_core=True)
    common = ("--engine", "native-tiles", "--package", str(grid / "pkg"), "--pages", str(pages), "--trips",
              str(grid / "trips.csv"), "--meter", "none", "--chunk", "2", "--cache-bytes", "400000")
    shas, reps = {}, {}
    for name, extra in (("one", ("--workers", "1")),
                        ("processes", ("--workers", "2")),
                        ("threads", ("--workers", "2", "--worker-mode", "threads")),
                        ("threads-own", ("--workers", "2", "--worker-mode", "threads", "--thread-cache", "own")),
                        ("threads-origin", ("--workers", "3", "--worker-mode", "threads", "--schedule", "origin")),
                        ("threads-input", ("--workers", "2", "--worker-mode", "threads", "--schedule", "input"))):
        report = tmp_path / "report.json"
        if report.exists():
            report.unlink()
        _, rep = _measure(tmp_path, *common, *extra)
        _check_common(rep)
        shas[name], reps[name] = rep["workload"]["output_sha256"], rep
    assert len(set(shas.values())) == 1, shas
    w = reps["threads"]["workload"]
    assert w["worker_mode"] == "threads" and w["ledger"]["processes"] == 1
    assert w["threads"]["thread_cache"] == "shared" and w["threads"]["routers_on_cache"] == 2
    stats = [s for s in w["router_stats"] if "worker" in s]
    assert [s["worker"] for s in stats] == [0, 1] and all(s["thread"] for s in stats)
    assert stats[1]["file_io_routing"]["bytes"] == 0 and "worker 0" in stats[1]["file_io_routing"]["scope"]
    assert all(s["route_cpu_s"] is not None for s in stats)
    assert reps["threads"]["bounds"]["loaded"] and reps["threads-own"]["workload"]["threads"]["thread_cache"] == "own"
    assert sum(x["trips"] for x in reps["threads-origin"]["workload"]["schedule"]["workers"].values()) == 13


def test_worker_threads_need_the_native_engine(grid, tmp_path):
    report = tmp_path / "report.json"
    env = dict(os.environ, PYTHONPATH=str(ROOT))
    p = subprocess.run([sys.executable, "-m", "opennav", "tiles", "measure", "--engine", "tiles", "--package",
                        str(grid / "pkg"), "--trips", str(grid / "trips.csv"), "--meter", "none", "--workers", "2",
                        "--worker-mode", "threads", "--report", str(report)],
                       capture_output=True, text=True, env=env, cwd=ROOT, timeout=600)
    assert p.returncode != 0 and "native-tiles" in p.stderr and not report.exists()


def test_measure_monolith_in_process(grid, tmp_path):
    p, rep = _measure(tmp_path, "--engine", "monolith", "--graph", str(grid / "graph.pkl"), "--trips",
                      str(grid / "trips.csv"), "--meter", "none")
    _check_common(rep)
    stats = rep["workload"]["router_stats"][0]["stages"]
    assert {"runtime", "loaded", "end"} <= set(stats)
    lines = rep["workload"]["ledger"]["peak_lines"]
    assert lines["graph"] > 0 and lines["router"] > 0
    assert "not a ledger-accounted engine" in rep["gate_evidence"]
    assert rep["ledger_vs_meter"] is None or "relative_difference" in rep["ledger_vs_meter"]  # still reported


def test_worker_output_is_independent_of_worker_count(grid, tmp_path):
    common = ("--engine", "tiles", "--package", str(grid / "pkg"), "--trips", str(grid / "trips.csv"),
              "--meter", "none", "--chunk", "3")
    _, one = _measure(tmp_path, *common, "--workers", "1")
    (tmp_path / "report.json").unlink()
    _, two = _measure(tmp_path, *common, "--workers", "2")
    assert one["workload"]["output_sha256"] == two["workload"]["output_sha256"]
    sched = two["workload"]["schedule"]
    assert sched["mode"] == "od" and sum(w["trips"] for w in sched["workers"].values()) == 13
    assert len(two["workload"]["balance"]["route_cpu_s"]) == 2
    w = two["workload"]   # denominators: every trip with a result row (bad row at 0 ms), and routed trips only
    assert w["cpu_ms_all_trips"]["trips"] == 13 and w["latency_ms_all_trips"]["trips"] == 13
    assert w["latency_ms"]["trips"] == w["cpu_ms_per_route"]["trips"] == w["routed"]
    (tmp_path / "report.json").unlink()
    _, org = _measure(tmp_path, *common, "--workers", "2", "--schedule", "origin")
    assert org["workload"]["schedule"]["mode"] == "origin"
    assert org["workload"]["output_sha256"] == one["workload"]["output_sha256"]
    (tmp_path / "report.json").unlink()
    _, inp = _measure(tmp_path, *common, "--workers", "2", "--schedule", "input")
    assert inp["workload"]["schedule"]["mode"] == "input"
    assert inp["workload"]["output_sha256"] == one["workload"]["output_sha256"]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object meter")
def test_measure_windows_job_object_enforces_and_labels(grid, tmp_path):
    p, rep = _measure(tmp_path, "--engine", "tiles", "--package", str(grid / "pkg"), "--trips",
                      str(grid / "trips.csv"), "--meter", "job", "--workers", "2", "--memory-max", "1500000000")
    _check_common(rep)
    m = rep["meter"]
    assert m["meter"] == "windows-job-object" and m["qualifying"] is False and "NOT a cgroup" in m["label"]
    assert m["limits_read_back"]["affinity_mask"] == "0x3" and m["limit_problems"] == []
    assert m["peak_bytes"] > 0 and m["memory_limit_hits"] == 0 and m["processes"] >= 3
    assert not rep["qualifying"]
    assert m["steady"]["processes"] == 3 and rep["workload"]["steady"]["acked"]
    assert rep["ledger_vs_meter_steady"]["meter_bytes"] == m["steady"]["comparable_bytes"]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object meter")
def test_job_object_memory_limit_is_enforced(tmp_path):
    from opennav.measure.winjob import JobObjectMeter
    m = JobObjectMeter(150_000_000, 2)
    try:
        rep = m.run([sys.executable, "-c", "b = [bytearray(10_000_000) for _ in range(40)]"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
    finally:
        m.cleanup()
    assert rep["returncode"] != 0 and rep["memory_limit_hits"] >= 1
    # PeakJobMemoryUsed includes the one rejected 10 MB request
    assert rep["peak_bytes"] <= 150_000_000 + 10_500_000


@pytest.mark.skipif(not CGROUP_E2E, reason="set OPENNAV_CGROUP_TEST=1 where the job may create cgroups (CI)")
def test_cgroup_meter_enforces_and_kills_a_canary(tmp_path):
    m = cg.CgroupMeter(150_000_000, 2, parent=CGROUP_PARENT)
    try:
        rep = m.run([sys.executable, "-c", "b = bytearray(400_000_000); b[::4096] = b'x' * len(b[::4096])"],
                    timeout=120)
    finally:
        m.cleanup()
    assert rep["limit_problems"] == [], rep
    assert rep["returncode"] != 0 and rep["oom_kills"] >= 1
    assert rep["peak_bytes"] <= 150_000_000


@pytest.mark.skipif(not CGROUP_E2E, reason="set OPENNAV_CGROUP_TEST=1 where the job may create cgroups (CI)")
def test_measure_real_cgroup_two_workers(grid, tmp_path):
    p, rep = _measure(tmp_path, "--engine", "tiles", "--package", str(grid / "pkg"), "--trips",
                      str(grid / "trips.csv"), "--meter", "cgroup", "--workers", "2", "--memory-max", "600000000",
                      *(["--cgroup-parent", CGROUP_PARENT] if CGROUP_PARENT else []))
    _check_common(rep)
    m = rep["meter"]
    assert m["meter"] == "linux-cgroup-v2" and m["limit_problems"] == [], m
    assert m["limits_read_back"]["memory_swap_max"] == "0" and m["oom_kills"] == 0
    assert 0 < m["peak_bytes"] <= 600_000_000 and m["samples"] > 0
    assert m["steady"]["memory_current"] and rep["workload"]["steady"]["acked"]
    assert rep["checks"]["completed"]["ok"] and rep["checks"]["no_oom"]["ok"]
    assert m["pgmajfault"] is not None and m["steady"]["smaps"]["processes"] >= 1
    io = [s["file_io"] for s in rep["workload"]["router_stats"]]
    # one 500-trip chunk: a worker may get no work, so only the sum of reads must be positive
    assert all(s["policy"] == "pread + fadvise(DONTNEED)" and s["drops"] >= s["reads"] for s in io), io
    assert sum(s["reads"] for s in io) > 0, io
    # route-start handshake: io.stat read at the start of routing, so the routing phase excludes load reads
    assert rep["workload"]["route_start_mark"] == {"acked": True}
    if m["io"].get("measured"):
        r = m["io"]["routing"]
        assert r["measured"] and 0 <= r["rbytes"] <= m["io"]["rbytes"], m["io"]
        assert rep["physical_io"]["basis"].startswith("routing phase")
        assert rep["physical_io"]["logical"]["bytes"] > 0
    print(json.dumps({k: rep[k] for k in ("checks", "ledger_vs_meter")}, indent=1))


def _exit_silently(code):
    os._exit(code)


def _say_then_exit(q):
    q.put(("fatal", 1, "MemoryError: said before exiting"))


def test_coordinator_counts_a_worker_that_dies_without_reporting():
    """A worker killed by a native abort (e.g. a Rust allocation refused at the Job Object limit) sends nothing;
    the coordinator must count it as fatal instead of waiting on the result queue forever."""
    import multiprocessing as mp
    from opennav.measure.workload import _recv
    ctx = mp.get_context("spawn")
    q = ctx.Queue()
    dead = ctx.Process(target=_exit_silently, args=(7,))
    said = ctx.Process(target=_say_then_exit, args=(q,))
    dead.start(); said.start()
    dead.join(60); said.join(60)
    first = _recv(q, {0: dead, 1: said}, {1}, poll=0.2)          # a message sent before exiting is delivered
    assert first == ("fatal", 1, "MemoryError: said before exiting")
    msg = _recv(q, {0: dead, 1: said}, {0}, poll=0.2)
    assert msg[0] == "fatal" and msg[1] == 0 and "exited with code 7" in msg[2]


def test_measure_passes_the_state_limit_to_the_router(grid, tmp_path):
    p, rep = _measure(tmp_path, "--engine", "tiles", "--package", str(grid / "pkg"), "--trips",
                      str(grid / "trips.csv"), "--meter", "none", "--max-states", "1")
    w = rep["workload"]
    assert w["routed"] == 0 and w["error_kinds"].get("SearchLimitError", 0) >= 1
    assert w["errors"] + w["not_routed"] == w["trips"]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows process memory API")
def test_process_memory_does_not_leak_per_call():
    """The Job Object meter calls process_memory ~40 times a second; a per-call ctypes Structure leaked 8 KB per
    call (the launcher reached 2.3 GB over a 2-hour national run)."""
    from opennav.measure.ledger import process_memory
    other = os.getppid()
    for _ in range(200):
        process_memory(other)
    before = process_memory()["PrivateUsage"]
    for _ in range(5000):
        assert process_memory(other)
    assert process_memory()["PrivateUsage"] - before < 4_000_000          # was ~40 MB for 5,000 calls
