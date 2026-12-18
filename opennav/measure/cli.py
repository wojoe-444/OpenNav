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
#: G8 is evaluated at the required throughput of #52: 100,000 trips in 3,600 s (owner decision, PR #123)
DEFAULT_TARGET_TRIPS_PER_S = 100_000 / 3_600
#: engines whose ledger is not a full account of their memory: the 15 % rule (design 8.2, G6) is reported for
#: them but is not a check. The monolith's ledger counts numpy arrays only (no Python objects, cKDTree internals
#: modelled, no per-query scratch); G0 records its peak and B/edge, it does not certify the ledger
NOT_LEDGER_ACCOUNTED = {"monolith": "the monolith ledger counts numpy arrays only (Python objects, cKDTree "
                                    "internals and per-query scratch are not in it); G0 does not include the "
                                    "15 % rule, which is G6's (design 8.2, section 12)"}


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
    ap.add_argument("--workers", type=int, default=1, help="workers (batch mode when > 1)")
    ap.add_argument("--worker-mode", choices=("processes", "threads"), default="processes",
                    help="workers as processes (each loads the engine) or as threads of one process that loads "
                         "it once (native-tiles only; each thread has its own thread router; WP2.2)")
    ap.add_argument("--thread-cache", choices=("shared", "own"), default="shared",
                    help="threads: one page cache shared by every thread with a budget of workers x "
                         "--cache-bytes (default), or one cache of --cache-bytes per thread")
    ap.add_argument("--chunk", type=int, default=500, help="trips per work unit handed to a worker")
    ap.add_argument("--schedule", choices=("od", "origin", "input"), default="od",
                    help="batch mode: 'od' (two-level OD locality: origin supercells, destinations swept inside, "
                         "cost-weighted macro-blocks with block stealing; opennav.measure.schedule); 'origin' sorts "
                         "by origin point and gives each worker a contiguous run, with stealing (design 9.2); "
                         "'input' hands out chunks in input order from one shared list")
    ap.add_argument("--start-method", choices=("spawn", "fork", "forkserver"), help="multiprocessing start method")
    ap.add_argument("--cache-bytes", type=int, default=32_000_000,
                    help="tiles: cache budget per worker (threads with a shared cache: workers x this, in one cache)")
    ap.add_argument("--max-states", type=int,
                    help="tiles: search state limit per query (router default 5,000,000); a trip over it is a "
                         "SearchLimitError row, and any such row fails the check `state_limit_not_hit`")
    ap.add_argument("--require-bounds", action="store_true",
                    help="native-tiles: fail unless every worker loaded the lower-bound graph (bounds.bin). The "
                         "router drops it silently when it does not fit the page budget; long trips then cost "
                         "several times more CPU")
    ap.add_argument("--disk-read-mb-s", type=float,
                    help="G8: the disk's measured uncached random-read rate in MB/s (`python -m benchmarks."
                         "multistate diskread`); with it, the check io_within_disk_budget requires (physical bytes "
                         "read per trip, cgroup io.stat) x --target-trips-per-s <= --max-io-fraction x this rate")
    ap.add_argument("--max-io-fraction", type=float, default=0.5, help="G8: allowed share of --disk-read-mb-s")
    ap.add_argument("--target-trips-per-s", type=float, default=DEFAULT_TARGET_TRIPS_PER_S,
                    help="G8: the throughput the disk must sustain, in trips per second (default 100,000 trips "
                         "/ 3,600 s, the #52 target). The burst rate of a run that routes faster is reported "
                         "as context only")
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


#: all-trips per-trip figures in the workload result (errors and failed trips included in the denominator); the
#: first name is the contract, the second is accepted too
ALL_TRIPS_CPU = ("cpu_ms_all_trips", "cpu_ms_per_trip")
ALL_TRIPS_LATENCY = ("latency_ms_all_trips", "latency_ms_per_trip")


def _first(d: dict, names) -> dict | None:
    for n in names:
        if isinstance(d.get(n), dict) and d[n].get("mean") is not None:
            return d[n]
    return None


def bounds_info(work: dict | None) -> dict:
    """Did every worker load the lower-bound graph? From each worker's `router_stats[].prepared.bound_bytes`."""
    stats = (work or {}).get("router_stats") or []
    prepared = [s.get("prepared") for s in stats if isinstance(s, dict)]
    if not prepared or all(p is None for p in prepared):
        return {"loaded": None, "reason": "no prepared native pages reported (engine without a bound graph)"}
    sizes = [(p or {}).get("bound_bytes") for p in prepared]
    return {"loaded": all(isinstance(b, int) and b > 0 for b in sizes), "bound_bytes": sizes}


def per_trip(work: dict | None) -> dict:
    """Per-trip CPU and latency over *all* trips. The workload's `cpu_ms_per_route` and `latency_ms` average the
    routed trips only, which flatters a run with failures (a trip that searched to exhaustion and failed is the
    expensive kind). Uses the workload's all-trips figures when it reports them; when every trip was routed the
    routed-only figures are the same thing; otherwise the denominator is unknown."""
    w = work or {}
    trips, routed = w.get("trips"), w.get("routed")
    cpu, lat = _first(w, ALL_TRIPS_CPU), _first(w, ALL_TRIPS_LATENCY)
    if cpu is not None:
        n = cpu.get("trips", cpu.get("n"))
        ok = n is None or n == trips
        return {"ok": ok, "basis": "all trips (workload)", "cpu_ms": cpu, "latency_ms": lat, "trips": trips,
                **({} if ok else {"reason": f"all-trips figure covers {n} of {trips} trips"})}
    if trips is not None and routed == trips:
        return {"ok": True, "basis": "every trip routed: routed-only figures are all-trips figures",
                "cpu_ms": w.get("cpu_ms_per_route"), "latency_ms": w.get("latency_ms"), "trips": trips}
    # each worker process reports the CPU it spent in its routing loop: their sum over all trips is a mean
    # per trip that includes the failed ones (and the loop's own small per-chunk overhead)
    ws = [s for s in (w.get("router_stats") or []) if isinstance(s, dict) and "worker" in s]
    if trips and ws and len(ws) == w.get("workers") and all(s.get("route_cpu_s") is not None for s in ws):
        total = sum(s["route_cpu_s"] for s in ws)
        routed_mean = (w.get("cpu_ms_per_route") or {}).get("mean")
        return {"ok": True, "basis": "sum of worker routing CPU / all trips (latency: routed trips only)",
                "cpu_ms": {"mean": round(total * 1000 / trips, 3), "trips": trips},
                "routed_only_cpu_ms_mean": routed_mean, "latency_ms": None, "trips": trips}
    return {"ok": False, "trips": trips, "routed": routed,
            "reason": f"the workload reports CPU and latency over routed trips only ({routed} of {trips}); "
                      f"per-trip figures over all trips ({' or '.join(ALL_TRIPS_CPU)}, or per-worker "
                      f"route_cpu_s) are missing"}


def _logical_reads(work: dict | None) -> dict | None:
    """Logical package-file bytes the routing phase asked for, summed over the processes that route: every
    `BoundedReader` read after load (`file_io_routing`), and of it the prepared pages + transit chunks (the
    `page_bytes_read` of `balance`). None for engines that do not read package files (the monolith)."""
    stats = [s for s in ((work or {}).get("router_stats") or []) if isinstance(s, dict)]
    fio = [s.get("file_io_routing") for s in stats]
    if not stats or any(f is None for f in fio):
        return None
    pages = [(s.get("prepared") or {}).get("bytes_read", 0) + (s.get("prepared") or {}).get("transit_bytes_read", 0)
             for s in stats]
    return {"bytes": sum(f["bytes"] for f in fio), "reads": sum(f["reads"] for f in fio),
            "page_bytes": sum(pages),
            "source": "BoundedReader bytes after load (file_io_routing), summed over routing processes; "
                      "page_bytes: prepared pages + transit chunks only"}


def io_rate(meter_rep: dict, work: dict | None, disk_read_mb_s: float | None, fraction: float,
            target_trips_per_s: float = DEFAULT_TARGET_TRIPS_PER_S) -> dict:
    """G8 at the required throughput (design 12, owner decision on PR #123):

        (physical bytes read per trip) x (target trips per second) <= fraction x the disk's random-read rate

    Physical bytes are the cgroup's io.stat reads (block layer: page-cache hits are not in them) over the
    routing phase when the meter read io.stat at route start, else over the whole run (load-time reads
    included: an upper bound). Per trip means over *all* trips, failures included. The burst rate (bytes /
    routing wall time) is context: a kernel that routes faster than the target reads faster for a shorter
    time, which is not what G8 limits."""
    io = meter_rep.get("io") or {}
    w = work or {}
    wall, trips = w.get("route_wall_s"), w.get("trips")
    routing = io.get("routing") or {}
    out = {"measured": bool(io.get("measured")), "source": io.get("source") or io.get("reason"),
           "read_bytes": io.get("rbytes"), "read_ios": io.get("rios"), "route_wall_s": wall, "trips": trips,
           "disk_read_mb_s": disk_read_mb_s, "max_fraction": fraction,
           "target_trips_per_s": round(target_trips_per_s, 4)}
    if not out["measured"]:
        return out
    if routing.get("measured"):
        out["routing_read_bytes"], out["routing_read_ios"] = routing["rbytes"], routing["rios"]
        basis, out["basis"] = routing["rbytes"], "routing phase (io.stat at route start and after the last route)"
        out["load_read_bytes"] = io["rbytes"] - routing["rbytes"]
    else:
        basis, out["basis"] = io["rbytes"], ("whole run, load-time reads included (an upper bound): "
                                             + (routing.get("reason") or "no routing-phase reading"))
    if trips:
        out["bytes_per_trip"] = round(basis / trips)
        out["required_mb_per_s"] = round(basis / trips * target_trips_per_s / 1e6, 3)
    if wall:
        out["burst_mb_per_s"] = round(basis / 1e6 / wall, 3)
        out["burst_note"] = "bytes / routing wall time of this run: context only, not the G8 figure"
    if disk_read_mb_s:
        out["budget_mb_per_s"] = round(fraction * disk_read_mb_s, 3)
        if out.get("required_mb_per_s") is not None:
            out["ratio"] = round(out["required_mb_per_s"] / out["budget_mb_per_s"], 4)
        if out.get("burst_mb_per_s") is not None:
            out["burst_fraction_of_disk"] = round(out["burst_mb_per_s"] / disk_read_mb_s, 4)
    logical = _logical_reads(work)
    if logical is not None:
        out["logical"] = logical
        if routing.get("measured") and logical["bytes"]:
            out["physical_over_logical"] = round(routing["rbytes"] / logical["bytes"], 4)
        if routing.get("measured") and logical["page_bytes"]:
            out["physical_over_page_bytes"] = round(routing["rbytes"] / logical["page_bytes"], 4)
    return out


def evaluate(meter_rep: dict, work: dict | None, *, target_peak: int | None, tolerance: float,
             launcher_bytes: int = 0, require_bounds: bool = False, disk_read_mb_s: float | None = None,
             max_io_fraction: float = 0.5, target_trips_per_s: float = DEFAULT_TARGET_TRIPS_PER_S,
             ledger_check: str | None = None) -> dict:
    """Checks and the ledger-vs-meter comparison. Pure function (unit-tested).

    `ledger_check`: None applies the 15 % ledger rule as a check; a reason string reports the comparison but
    does not check it (engines whose ledger is not a full account, see NOT_LEDGER_ACCOUNTED)."""
    checks: dict[str, dict] = {}
    completed = bool(work) and not work.get("fatal") and meter_rep.get("returncode") == 0 \
        and not meter_rep.get("timed_out")
    checks["completed"] = {"ok": completed, "returncode": meter_rep.get("returncode"),
                           "timed_out": meter_rep.get("timed_out"), "fatal": (work or {}).get("fatal")}
    if work:
        checks["all_trips_accounted"] = {"ok": work.get("not_routed", 1) == 0,
                                         "trips": work.get("trips"), "routed": work.get("routed"),
                                         "errors": work.get("errors"), "not_routed": work.get("not_routed")}
        hits = (work.get("error_kinds") or {}).get("SearchLimitError", 0)
        checks["state_limit_not_hit"] = {"ok": hits == 0, "search_limit_errors": hits,
                                         "note": "a trip over the state limit is a capacity failure, not 'no route'"}
    pt = per_trip(work)
    if work:
        checks["all_trips_denominators"] = {k: v for k, v in pt.items() if k in ("ok", "basis", "reason", "trips")}
    bounds = bounds_info(work)
    if require_bounds:
        checks["bounds_loaded"] = {"ok": bounds["loaded"] is True, **bounds}
    io = io_rate(meter_rep, work, disk_read_mb_s, max_io_fraction, target_trips_per_s)
    if disk_read_mb_s:
        need = io.get("required_mb_per_s")
        checks["io_within_disk_budget"] = {
            "ok": need is not None and need <= io["budget_mb_per_s"],
            **{k: io.get(k) for k in ("bytes_per_trip", "target_trips_per_s", "required_mb_per_s",
                                      "budget_mb_per_s", "ratio", "burst_mb_per_s", "basis")},
            **({} if need is not None else {"reason": io.get("source") or "physical reads or trips not measured"})}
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
    ledger_rule = {"applied": ledger_check is None, **({} if ledger_check is None else {"reason": ledger_check})}
    if ledger_check is not None:  # comparison still reported (ledger_vs_meter*), see NOT_LEDGER_ACCOUNTED
        pass
    elif basis is not None:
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
    if ledger_check is not None:
        evidence += "; ledger rule not checked (not a ledger-accounted engine)"
    if meter_rep.get("limit_binding"):
        evidence += ("; the limit was binding (memory.peak = the cap, page cache reclaimed): this shows the run fits "
                     "under the cap, not its unconstrained peak")
    return {"checks": checks, "all_checks_ok": all_ok, "accounting_reliable": bool(basis and basis["within"]),
            "per_trip": pt, "bounds": bounds, "physical_io": io, "ledger_rule": ledger_rule,
            "ledger_vs_meter": lvm, "ledger_vs_meter_steady": steady, "qualifying": qualifying and all_ok,
            "gate_evidence": evidence}


def run(args) -> int:
    from .host import device_io, device_io_delta, host_report
    if args.engine == "monolith" and args.package:
        raise SystemExit("--package is for tile engines")
    if args.engine != "monolith" and not args.package:
        raise SystemExit("--package is required for tile engines")
    if args.worker_mode == "threads" and args.workers > 1 and args.engine != "native-tiles":
        raise SystemExit("--worker-mode threads needs --engine native-tiles (the Python engines hold the GIL)")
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
            "worker_mode": args.worker_mode, "thread_cache": args.thread_cache,
            "start_method": args.start_method,
            "cache_bytes": args.cache_bytes, "max_states": args.max_states,
            "output": str(args.output) if args.output else None,
            "result": str(work_dir / "result.json"), "sync_dir": str(work_dir)}
    meter = make_meter(args)
    spec["io_marks"] = bool(getattr(meter, "io_marks", False))
    (work_dir / "spec.json").write_text(json.dumps(spec))
    env = dict(os.environ)
    for k in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        env.setdefault(k, "1")
    root = str(Path(__file__).resolve().parents[2])
    env["PYTHONPATH"] = root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    argv = [sys.executable, "-m", "opennav.measure.workload", str(work_dir / "spec.json")]
    data_path = args.package or args.graph or Path.cwd()
    host = host_report(data_path, disk_label=args.disk_label, disk_read_mb_s=args.disk_read_mb_s)
    dev0 = device_io(data_path)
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
    device = device_io_delta(dev0, device_io(data_path), m.get("wall_s"))
    res_path = work_dir / "result.json"
    work = json.loads(res_path.read_text()) if res_path.exists() else None
    stderr_tail = (work_dir / "stderr.txt").read_text(errors="replace")[-4000:]
    ev = evaluate(m, work, target_peak=args.target_peak, tolerance=args.ledger_tolerance,
                  launcher_bytes=launcher_bytes, require_bounds=args.require_bounds,
                  disk_read_mb_s=args.disk_read_mb_s, max_io_fraction=args.max_io_fraction,
                  target_trips_per_s=args.target_trips_per_s, ledger_check=NOT_LEDGER_ACCOUNTED.get(args.engine))
    report = {"schema": "opennav-measure/1", "measured_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
              "note": args.note, "argv": sys.argv[1:], "host": host, "spec": {k: v for k, v in spec.items()
                                                                               if k != "result"},
              "meter": m, "workload": work, "device_io": device, **ev, "stderr_tail": stderr_tail if not ev["all_checks_ok"] else ""}
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, indent=1, default=str))
    print(summary(report))
    return 0 if ev["all_checks_ok"] else 1


def io_line(io: dict) -> str:
    """One report line for G8: physical bytes/trip, the required rate at the target, the budget, the ratio;
    then the burst rate and the logical-vs-physical comparison as context."""
    if not io.get("measured"):
        return f"physical reads: not measured [{io.get('source')}]"
    mb = 1e6
    bpt = io.get("bytes_per_trip")
    text = (f"physical reads: {io.get('read_bytes')} B whole run"
            + (f", {io['routing_read_bytes']} B routing" if io.get("routing_read_bytes") is not None else "")
            + (f"; {bpt / mb:.3f} MB/trip x {io.get('target_trips_per_s')} trips/s = {io.get('required_mb_per_s')} "
               f"MB/s required" if bpt is not None else "")
            + (f" vs budget {io.get('budget_mb_per_s')} MB/s ({io.get('max_fraction')} x {io.get('disk_read_mb_s')}): "
               f"ratio {io.get('ratio')}" if io.get("budget_mb_per_s") is not None else "")
            + f"; burst {io.get('burst_mb_per_s')} MB/s (context) [{io.get('source')}; {io.get('basis')}]")
    lg = io.get("logical")
    if lg:
        text += (f"\nlogical reads (routing): {lg['bytes']} B package files, of which {lg['page_bytes']} B pages+transit; "
                 f"physical/logical {io.get('physical_over_logical')}, physical/pages {io.get('physical_over_page_bytes')}")
    return text


def summary(rep: dict) -> str:
    m, w = rep["meter"], rep.get("workload") or {}
    def mb(b):
        return "n/a" if b is None else f"{b / 1e6:.1f} MB"
    lvm = rep.get("ledger_vs_meter") or {}
    st = rep.get("ledger_vs_meter_steady") or {}
    pt, bd, io = rep.get("per_trip") or {}, rep.get("bounds") or {}, rep.get("physical_io") or {}
    lines = [f"meter: {m['meter']} ({'qualifying' if m.get('qualifying') else 'NOT qualifying'})",
             f"workload: {w.get('engine')} x{w.get('workers')} workers ({w.get('worker_mode')}), "
             f"{w.get('routed')}/{w.get('trips')} routed, "
             f"{w.get('errors')} errors, route wall {w.get('route_wall_s')} s, "
             f"p50 {((w.get('latency_ms') or {}).get('p50'))} ms",
             f"peak: {mb(m.get('peak_bytes'))} [{m.get('peak_source')}], oom_kills {m.get('oom_kills')}, "
             f"limit hits {m.get('memory_limit_hits')}"
             + (f", LIMIT BINDING (reclaim events {m.get('limit_reclaim_events')}, max sampled anon "
                f"{mb(m.get('max_sampled_anon'))})" if m.get("limit_binding") else ""),
             f"per trip (all trips): {(pt.get('cpu_ms') or {}).get('mean')} CPU-ms mean [{pt.get('basis') or pt.get('reason')}]"
             f"; bounds loaded: {bd.get('loaded')}",
             io_line(io),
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
