"""`opennav tiles measure` (also `python -m opennav.measure`): run N routes or a batch under a meter, write a report.

    opennav tiles measure --engine monolith --graph graph.pkl --trips trips.csv --limit 100 --report g0.json
    opennav tiles measure --engine native-tiles --package pkg --pages pages --trips trips.csv \\
        --workers 2 --cache-bytes 32000000 --memory-max 350000000 --target-peak 350000000 --report g6.json

Meters (`--meter`): `cgroup` (Linux cgroup v2, a fresh child group; qualifying), `cgroup-self` (the group this
process runs in, e.g. under `systemd-run --scope`; qualifying), `job` (Windows Job Object proxy; enforced but
never qualifying), `none` (observe only; never qualifying). `auto` picks cgroup on Linux with cgroup v2 and job
on Windows. The launcher itself stays outside the group in `cgroup`/`job` modes; it imports only the standard
library, so in `cgroup-self` mode it adds a few MB, which the report includes.

Exit status: 0 when the workload completed and every requested check passed, 1 when a check failed, 2 on a
usage or setup error. A non-qualifying meter never makes a gate pass: `gate_evidence` says so.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .ledger import process_memory
from .workload import ENGINES

DEFAULT_TOLERANCE = 0.15  # design 8.2: |ledger - meter| <= 15 %


class ObserveMeter:
    """No limits; records only what the OS reports about the finished child. Never qualifying."""
    kind = "observe-only"
    qualifying = False

    def __init__(self, memory_max: int, cpus: int = 2, **_):
        self.memory_max, self.cpus = memory_max, cpus

    def run(self, argv, *, env=None, cwd=None, stdout=None, stderr=None, timeout=None, sync_dir=None) -> dict:
        t0 = time.monotonic()
        proc = subprocess.Popen(argv, env=env, cwd=cwd, stdout=stdout, stderr=stderr)
        timed_out = False
        try:
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            proc.kill()
            rc = proc.wait()
        wall = time.monotonic() - t0
        peak = None
        try:
            import resource
            peak = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss * (1 if sys.platform == "darwin" else 1024)
        except ImportError:
            pass
        return {"meter": self.kind, "qualifying": False, "label": "observe only: no limit enforced",
                "limits_requested": {"memory_max": self.memory_max, "cpus": self.cpus}, "limit_problems":
                ["no limits enforced"], "returncode": rc, "timed_out": timed_out, "wall_s": round(wall, 3),
                "peak_bytes": peak, "peak_source": "largest single child max RSS (not a sum across workers)",
                "comparable_peak_bytes": None, "oom_kills": None}

    def cleanup(self):
        pass


def make_meter(args):
    kind = args.meter
    if kind == "auto":
        if sys.platform == "win32":
            kind = "job"
        else:
            from .cgroup import cgroup_available
            kind = "cgroup" if cgroup_available() else "none"
    if kind in ("cgroup", "cgroup-self"):
        from .cgroup import CgroupMeter
        return CgroupMeter(args.memory_max, args.cpus, mode="create" if kind == "cgroup" else "self",
                           parent=args.cgroup_parent, sample_hz=args.sample_hz)
    if kind == "job":
        if sys.platform != "win32":
            raise SystemExit("--meter job is Windows only")
        from .winjob import JobObjectMeter
        return JobObjectMeter(args.memory_max, args.cpus, cpu_mode=args.cpu_mode, sample_hz=args.sample_hz)
    return ObserveMeter(args.memory_max, args.cpus)


def add_arguments(ap: argparse.ArgumentParser) -> None:
    ap.add_argument("--engine", choices=ENGINES, required=True)
    ap.add_argument("--graph", type=Path, help="monolith: a graph.pkl to load (default: the region's prebuilt graph)")
    ap.add_argument("--region", default="atlanta", help="monolith: region for Engine.load when --graph is not given")
    ap.add_argument("--package", type=Path, help="tiles: tile package directory")
    ap.add_argument("--pages", type=Path, help="native-tiles: prepared page directory (prepare_pages)")
    ap.add_argument("--library", type=Path, help="native-tiles: native library (default OPENNAV_TILE_LIBRARY)")
    ap.add_argument("--trips", type=Path, help="trip CSV in `opennav batch` input format")
    ap.add_argument("--make-trips", type=int, metavar="N",
                    help="first write N trips sampled from the graph/package node coordinates to --trips "
                         "(outside the meter; seeded, deterministic)")
    ap.add_argument("--seed", type=int, default=52)
    ap.add_argument("--departure", default="2026-11-18T08:15:00-05:00",
                    help="--make-trips: first departure; each trip is one minute later (wraps daily)")
    ap.add_argument("--limit", type=int, help="route only the first N trips")
    ap.add_argument("--workers", type=int, default=1, help="worker processes (batch mode when > 1)")
    ap.add_argument("--chunk", type=int, default=500, help="trips per work unit handed to a worker")
    ap.add_argument("--schedule", choices=("origin", "input"), default="origin",
                    help="batch mode: 'origin' sorts trips by origin tile (Morton order) and gives each worker a "
                         "contiguous run of chunks, with stealing (design 9.2); 'input' hands out chunks in input "
                         "order from one shared list")
    ap.add_argument("--start-method", choices=("spawn", "fork", "forkserver"), help="multiprocessing start method")
    ap.add_argument("--cache-bytes", type=int, default=32_000_000, help="tiles: per-worker cache budget")
    ap.add_argument("--meter", choices=("auto", "cgroup", "cgroup-self", "job", "none"), default="auto")
    ap.add_argument("--memory-max", type=int, default=1_000_000_000, help="enforced limit in bytes")
    ap.add_argument("--cpus", type=int, default=2)
    ap.add_argument("--cpu-mode", choices=("affinity", "rate"), default="affinity", help="job meter: CPU cap kind")
    ap.add_argument("--cgroup-parent", type=Path, help="cgroup meter: parent directory (default /sys/fs/cgroup)")
    ap.add_argument("--sample-hz", type=float, default=10.0)
    ap.add_argument("--target-peak", type=int, help="also check meter peak <= this many bytes (e.g. G6: 350000000)")
    ap.add_argument("--ledger-tolerance", type=float, default=DEFAULT_TOLERANCE)
    ap.add_argument("--timeout", type=float, default=3660.0)
    ap.add_argument("--output", type=Path, help="write routed rows here (id,distance_m,duration_s,error)")
    ap.add_argument("--report", type=Path, required=True)
    ap.add_argument("--disk-label", help="free-text disk class label added to the report (e.g. 'NVMe, local')")
    ap.add_argument("--note", help="free-text note stored in the report")


def make_trips(args) -> int:
    """Sample N origin/destination pairs from node coordinates (graph or package), jittered by <= ~20 m."""
    import csv
    import random
    from datetime import datetime, timedelta
    import numpy as np  # outside the meter
    if args.engine == "monolith":
        from ..engine.graph import RoadGraph
        if args.graph:
            g = RoadGraph.load(args.graph)
        else:
            from ..data.regions import region_dir
            g = RoadGraph.load(region_dir(args.region) / "graph.pkl")
        lat, lon = np.asarray(g.node_lat), np.asarray(g.node_lon)
    else:
        from ..tiles import TileStore
        store = TileStore(args.package)
        parts = [store.load(t["id"]).c for t in store.tiles if t["edges"]]
        lat = np.concatenate([c["node_lat"] for c in parts])
        lon = np.concatenate([c["node_lon"] for c in parts])
    rng = random.Random(args.seed)
    when = datetime.fromisoformat(args.departure)
    args.trips.parent.mkdir(parents=True, exist_ok=True)
    with open(args.trips, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["id", "origin_lat", "origin_lon", "destination_lat", "destination_lon", "departure"])
        for i in range(args.make_trips):
            a, b = rng.randrange(len(lat)), rng.randrange(len(lat))
            j = [rng.uniform(-0.0002, 0.0002) for _ in range(4)]
            t = when + timedelta(minutes=i % 1440)
            w.writerow([i, f"{lat[a] + j[0]:.7f}", f"{lon[a] + j[1]:.7f}", f"{lat[b] + j[2]:.7f}",
                        f"{lon[b] + j[3]:.7f}", t.isoformat()])
    return args.make_trips


def evaluate(meter_rep: dict, work: dict | None, *, target_peak: int | None, tolerance: float,
             launcher_bytes: int = 0) -> dict:
    """Checks and the ledger-vs-meter comparison. Pure function (unit-tested)."""
    checks: dict[str, dict] = {}
    completed = bool(work) and not work.get("fatal") and meter_rep.get("returncode") == 0 \
        and not meter_rep.get("timed_out")
    checks["completed"] = {"ok": completed, "returncode": meter_rep.get("returncode"),
                           "timed_out": meter_rep.get("timed_out"), "fatal": (work or {}).get("fatal")}
    if work:
        checks["all_trips_accounted"] = {"ok": work.get("not_routed", 1) == 0,
                                         "trips": work.get("trips"), "routed": work.get("routed"),
                                         "errors": work.get("errors"), "not_routed": work.get("not_routed")}
    oom = meter_rep.get("oom_kills")
    hits = meter_rep.get("memory_limit_hits")
    checks["no_oom"] = {"ok": (oom in (0, None)) and (hits in (0, None)) and (oom is not None or hits is not None),
                        "oom_kills": oom, "memory_limit_hits": hits}
    problems = meter_rep.get("limit_problems") or []
    checks["limits_enforced"] = {"ok": not problems, "problems": problems}
    if "limit_binding" in meter_rep:  # cgroup: a peak equal to the cap is the cap, not the demand
        checks["limit_not_binding"] = {"ok": not meter_rep["limit_binding"],
                                       "reclaim_events": meter_rep.get("limit_reclaim_events")}
    peak = meter_rep.get("peak_bytes")
    if target_peak is not None:
        checks["peak_within_target"] = {"ok": peak is not None and peak <= target_peak, "peak_bytes": peak,
                                        "target": target_peak}
    extra = f" + launcher {launcher_bytes} B (cgroup-self)" if launcher_bytes else ""

    def compare(led, met, source, note):
        rel = (led - met) / met
        return {"ledger_bytes": led, "meter_bytes": met, "meter_source": source,
                "relative_difference": round(rel, 4), "tolerance": tolerance, "within": abs(rel) <= tolerance,
                "note": note + extra}
    lvm = steady = None
    comp = meter_rep.get("comparable_peak_bytes")
    if work and work.get("ledger") and comp:
        lvm = compare(work["ledger"]["peak_sum_of_process_peaks"] + launcher_bytes, comp,
                      meter_rep.get("comparable_source"),
                      "peak: sum of per-process ledger peaks (an upper bound on the peak of the sum) vs the meter's "
                      "peak, which may be a load-time transient the ledger cannot see")
        lvm["ledger_lines_at_peak"] = work["ledger"]["peak_lines"]
    ms, ws = meter_rep.get("steady"), (work or {}).get("steady")
    if ms and ws and ws.get("acked") and ms.get("comparable_bytes"):
        steady = compare(ws["ledger_total"] + launcher_bytes, ms["comparable_bytes"], ms.get("comparable_source"),
                         f"after warm-up: every process alive after its last route ({ws['processes']} processes)")
    # design 8.2: the consistency rule applies after warm-up; the peak comparison is reported alongside
    basis = steady or lvm
    if basis is not None:
        checks["ledger_within_tolerance"] = {"ok": basis["within"], "relative_difference": basis["relative_difference"],
                                             "compared": "after warm-up" if steady else "at peak (no steady reading)"}
    else:
        checks["ledger_within_tolerance"] = {"ok": False, "reason": "no comparable meter figure or no ledger"}
    all_ok = all(c["ok"] for c in checks.values())
    qualifying = bool(meter_rep.get("qualifying"))
    if not all_ok:
        evidence = "FAIL: " + ", ".join(k for k, c in checks.items() if not c["ok"])
    elif qualifying:
        evidence = "pass (qualifying cgroup v2 measurement)"
    else:
        evidence = f"pass on a non-qualifying meter ({meter_rep.get('meter')}): proxy evidence only, not a gate pass"
    if meter_rep.get("limit_binding"):
        evidence += ("; the limit was binding (memory.peak = the cap, page cache reclaimed): this shows the run fits "
                     "under the cap, not its unconstrained peak")
    return {"checks": checks, "all_checks_ok": all_ok, "accounting_reliable": bool(basis and basis["within"]),
            "ledger_vs_meter": lvm, "ledger_vs_meter_steady": steady, "qualifying": qualifying and all_ok,
            "gate_evidence": evidence}


def run(args) -> int:
    from .host import host_report
    if args.engine == "monolith" and args.package:
        raise SystemExit("--package is for tile engines")
    if args.engine != "monolith" and not args.package:
        raise SystemExit("--package is required for tile engines")
    if not args.trips:
        raise SystemExit("--trips is required")
    if args.make_trips:
        make_trips(args)
    if not args.trips.exists():
        raise SystemExit(f"{args.trips} does not exist (use --make-trips N to create it)")
    work_dir = Path(tempfile.mkdtemp(prefix="opennav-measure-"))
    spec = {"engine": args.engine, "graph": str(args.graph) if args.graph else None, "region": args.region,
            "package": str(args.package) if args.package else None,
            "pages": str(args.pages) if args.pages else None,
            "library": str(args.library) if args.library else None, "trips": str(args.trips), "limit": args.limit,
            "workers": args.workers, "chunk": args.chunk, "schedule": args.schedule,
            "start_method": args.start_method,
            "cache_bytes": args.cache_bytes, "output": str(args.output) if args.output else None,
            "result": str(work_dir / "result.json"), "sync_dir": str(work_dir)}
    (work_dir / "spec.json").write_text(json.dumps(spec))
    env = dict(os.environ)
    for k in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        env.setdefault(k, "1")
    root = str(Path(__file__).resolve().parents[2])
    env["PYTHONPATH"] = root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    argv = [sys.executable, "-m", "opennav.measure.workload", str(work_dir / "spec.json")]
    data_path = args.package or args.graph or Path.cwd()
    host = host_report(data_path, disk_label=args.disk_label)
    meter = make_meter(args)
    if hasattr(meter, "prepare_dir"):
        meter.prepare_dir(work_dir)
    launcher_bytes = 0
    try:
        with open(work_dir / "stdout.txt", "wb") as so, open(work_dir / "stderr.txt", "wb") as se:
            m = meter.run(argv, env=env, stdout=so, stderr=se, timeout=args.timeout,
                          sync_dir=None if isinstance(meter, ObserveMeter) else work_dir)
        if getattr(meter, "mode", None) == "self":
            launcher_bytes = process_memory().get("charged") or 0
    finally:
        meter.cleanup()
    res_path = work_dir / "result.json"
    work = json.loads(res_path.read_text()) if res_path.exists() else None
    stderr_tail = (work_dir / "stderr.txt").read_text(errors="replace")[-4000:]
    ev = evaluate(m, work, target_peak=args.target_peak, tolerance=args.ledger_tolerance,
                  launcher_bytes=launcher_bytes)
    report = {"schema": "opennav-measure/1", "measured_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
              "note": args.note, "argv": sys.argv[1:], "host": host, "spec": {k: v for k, v in spec.items()
                                                                               if k != "result"},
              "meter": m, "workload": work, **ev, "stderr_tail": stderr_tail if not ev["all_checks_ok"] else ""}
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, indent=1, default=str))
    print(summary(report))
    return 0 if ev["all_checks_ok"] else 1


def summary(rep: dict) -> str:
    m, w = rep["meter"], rep.get("workload") or {}
    mb = (lambda b: "n/a" if b is None else f"{b / 1e6:.1f} MB")
    lvm = rep.get("ledger_vs_meter") or {}
    st = rep.get("ledger_vs_meter_steady") or {}
    lines = [f"meter: {m['meter']} ({'qualifying' if m.get('qualifying') else 'NOT qualifying'})",
             f"workload: {w.get('engine')} x{w.get('workers')} workers, {w.get('routed')}/{w.get('trips')} routed, "
             f"{w.get('errors')} errors, route wall {w.get('route_wall_s')} s, "
             f"p50 {((w.get('latency_ms') or {}).get('p50'))} ms",
             f"peak: {mb(m.get('peak_bytes'))} [{m.get('peak_source')}], oom_kills {m.get('oom_kills')}, "
             f"limit hits {m.get('memory_limit_hits')}"
             + (f", LIMIT BINDING (reclaim events {m.get('limit_reclaim_events')}, max sampled anon "
                f"{mb(m.get('max_sampled_anon'))})" if m.get("limit_binding") else ""),
             f"ledger {mb(lvm.get('ledger_bytes'))} vs meter {mb(lvm.get('meter_bytes'))}: "
             f"{lvm.get('relative_difference')} at peak; after warm-up {mb(st.get('ledger_bytes'))} vs "
             f"{mb(st.get('meter_bytes'))}: {st.get('relative_difference')}",
             f"result: {rep['gate_evidence']}"]
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="opennav tiles measure", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    add_arguments(ap)
    args = ap.parse_args(argv)
    try:
        return run(args)
    except (RuntimeError, OSError) as e:
        print(f"measure: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
