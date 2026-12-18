"""The measured workload: route a trip CSV on the monolithic engine or a tile package, in 1..N processes.

Run by `opennav tiles measure` inside the meter as ``python -m opennav.measure.workload SPEC.json``. The
coordinator imports only the standard library (no numpy) and, with ``workers > 1``, hands chunks of trips to
worker processes dynamically (design 9.2); results are written back by trip index so output order and values
do not depend on scheduling. Each process keeps its own `Ledger`; the coordinator merges them.

Trip CSV: the `opennav batch` input format (``id,origin_lat,origin_lon,destination_lat,destination_lon,
departure``). Output CSV: ``id,distance_m,duration_s,error``. A failed trip is an error row, never a route.
"""
from __future__ import annotations

import bisect
import csv
import hashlib
import json
import math
import os
import sys
import time
from collections import deque
from datetime import datetime
from pathlib import Path

from .ledger import Ledger, activate, arrays_nbytes, merge_reports, process_memory

ENGINES = ("monolith", "tiles", "native-tiles")


# ---------------------------------------------------------------------------- trips
def read_trips(path: str, limit: int | None = None) -> list[tuple]:
    """[(index, id, (lat, lon), (lat, lon), departure_iso) | (index, id, None, None, error)]."""
    out = []
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = csv.reader(f)
        header = next(rows)
        pos = {name: i for i, name in enumerate(header)}
        need = ("id", "origin_lat", "origin_lon", "destination_lat", "destination_lon", "departure")
        if any(n not in pos for n in need):
            raise ValueError(f"{path}: header must contain {', '.join(need)}")
        for row in rows:
            if not row or not any(c.strip() for c in row):
                continue
            if limit is not None and len(out) >= limit:
                break
            i = len(out)
            try:
                o = (float(row[pos["origin_lat"]]), float(row[pos["origin_lon"]]))
                d = (float(row[pos["destination_lat"]]), float(row[pos["destination_lon"]]))
                out.append((i, row[pos["id"]], o, d, row[pos["departure"]].strip()))
            except (ValueError, IndexError) as e:
                out.append((i, row[pos["id"]] if len(row) > pos["id"] else str(i), None, None, f"bad row: {e}"))
    return out


# ---------------------------------------------------------------------------- origin-tile scheduling (design 9.2)
def _spread32(x: int) -> int:
    x &= 0xFFFFFFFF
    x = (x | (x << 16)) & 0x0000FFFF0000FFFF
    x = (x | (x << 8)) & 0x00FF00FF00FF00FF
    x = (x | (x << 4)) & 0x0F0F0F0F0F0F0F0F
    x = (x | (x << 2)) & 0x3333333333333333
    return (x | (x << 1)) & 0x5555555555555555


def morton_code(lat: float, lon: float) -> int:
    """`opennav.tiles.keys.morton` for one point, in pure Python (the coordinator does not import numpy)."""
    top = float(2 ** 32)
    qx = int(min(max(math.floor((lon + 180.0) / 360.0 * top), 0.0), top - 1))
    qy = int(min(max(math.floor((lat + 90.0) / 180.0 * top), 0.0), top - 1))
    return (_spread32(qx) << 1) | _spread32(qy)


def package_boundaries(package: str | None) -> list[int] | None:
    """The tile boundaries (Morton codes) from a package manifest, read without numpy; None if unavailable."""
    if not package:
        return None
    try:
        m = json.loads((Path(package) / "manifest.json").read_text())
        return [int(b, 16) for b in m["boundaries"]]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def origin_tile(trip: tuple, boundaries: list[int] | None) -> int | None:
    if trip[2] is None or boundaries is None:
        return None
    return bisect.bisect_right(boundaries, morton_code(*trip[2]))


def order_trips(trips: list, schedule: str) -> list:
    """The dispatch order. "origin": by the Morton code of the origin point, which orders trips by origin tile
    (tiles are contiguous Morton ranges) and by position inside a tile; ties keep input order and unparsable
    rows go last. "input": input order. Trip indices are fixed before dispatch and results are written back by
    index, so the order never changes the output."""
    if schedule == "origin":
        return sorted(trips, key=lambda t: (0, morton_code(*t[2]), t[0]) if t[2] is not None else (1, 0, t[0]))
    if schedule == "input":
        return list(trips)
    raise ValueError("schedule must be 'origin' or 'input'")


class ChunkScheduler:
    """Dynamic hand-out of work to workers (design 9.2), one piece in flight per worker.

    affinity=True ("origin"): worker w owns a contiguous run of the origin-sorted trips, so the workers' origin
    tiles are mostly disjoint. Pieces are guided: at most `chunk` trips and at most half of what is left in the
    run, so a run ends in small pieces. A worker whose run is empty steals half (at most `chunk`) of the
    largest remaining run, from its far end. Cost per trip varies a lot (a trip that pages in many tiles costs
    10x the median), so fixed-size final pieces would leave one worker running alone at the end.
    affinity=False ("input"): one shared list in input order, fixed pieces of `chunk` trips (the behaviour
    before 9.2)."""

    def __init__(self, order: list, chunk: int, workers: int, affinity: bool):
        self.chunk = max(1, int(chunk))
        self.affinity = affinity
        n = len(order)
        if affinity:
            self.owned = [deque(order[w * n // workers:(w + 1) * n // workers]) for w in range(workers)]
        else:
            self.owned = [deque(order)]
        self.log = {w: {"pieces": 0, "stolen": 0, "trips": 0, "stolen_trips": 0, "cpu_ms": 0.0}
                    for w in range(workers)}

    def _size(self, left: int) -> int:
        return min(self.chunk, max(1, -(-left // 2))) if self.affinity else min(self.chunk, left)

    def next(self, w: int):
        own = self.owned[w] if self.affinity else self.owned[0]
        if own:
            piece = [own.popleft() for _ in range(self._size(len(own)))]
            stolen = False
        else:
            victim = max(self.owned, key=len)
            if not victim:
                return None
            piece = [victim.pop() for _ in range(self._size(len(victim)))][::-1]
            stolen = True
        rec = self.log[w]
        rec["pieces"] += 1
        rec["trips"] += len(piece)
        if stolen:
            rec["stolen"] += 1
            rec["stolen_trips"] += len(piece)
        return piece


def _departure(text: str) -> datetime:
    s = text[:-1] + "+00:00" if text[-1:] in "zZ" else text
    dt = datetime.fromisoformat(s)
    if dt.utcoffset() is None:
        raise ValueError(f"departure {text!r} has no UTC offset")
    return dt


# ---------------------------------------------------------------------------- engines (heavy imports here)
class _Monolith:
    def __init__(self, spec: dict, ledger: Ledger):
        from ..engine import Engine
        from ..engine.graph import RoadGraph
        from ..engine.summary import route_summary
        self._route = route_summary
        ledger.mark_runtime()  # interpreter + numpy/scipy/pyarrow + engine modules, before any data
        self.stages = {"runtime": process_memory()}
        t0 = time.perf_counter()
        if spec.get("graph"):
            self.engine = Engine(RoadGraph.load(Path(spec["graph"])))
        else:
            self.engine = Engine.load(spec.get("region") or "atlanta", log=lambda *_: None)
        self.load_s = time.perf_counter() - t0
        eng = self.engine
        seen: set = set()
        # shared `seen` set: an array reachable from two components is counted once, under the first
        ledger.gauge("graph", "monolith", lambda: arrays_nbytes(eng.graph, 2, seen.copy()))
        g = ledger.line("graph")
        ledger.set("cost_model", "monolith", 0)
        ledger.gauge("cost_model", "monolith",
                     lambda: arrays_nbytes(eng.model, 2, _ids_of(eng.graph)), basis="nbytes")
        ledger.gauge("router", "monolith",
                     lambda: arrays_nbytes(eng.router, 2, _ids_of(eng.graph, eng.model)) + _kdtree_bytes(eng.router),
                     basis="nbytes+model(kdtree nodes)")
        self.info = {"edges": int(eng.graph.n_edges), "nodes": int(eng.graph.n_nodes), "graph_array_bytes": g}
        self.stages["loaded"] = process_memory()

    def route(self, o, d, when):
        return self._route(self.engine, o, d, _departure(when))

    def stats(self) -> dict:
        return {"stages": self.stages}


def _ids_of(*objs) -> set:
    """ids of arrays already counted under another line, so the next line does not count them again."""
    seen: set = set()
    for o in objs:
        arrays_nbytes(o, 2, seen)
    return seen


def _kdtree_bytes(router) -> int:
    """cKDTree: its data/indices arrays are exact; its node array is modelled at 64 B/node (scipy's ckdtreenode
    is 7 x 8 B + padding). Zero when the router has no tree."""
    for v in vars(router).values():
        if type(v).__name__ in ("cKDTree", "KDTree"):
            n = int(getattr(v, "size", 0))
            return int(v.data.nbytes) + int(v.indices.nbytes) + 64 * max(0, 2 * n // max(1, int(v.leafsize)))
    return 0


class _Tiles:
    def __init__(self, spec: dict, ledger: Ledger, native: bool):
        from ..tiles import TileStore
        from ..tiles.keys import TileError  # noqa: F401  (import cost belongs in the runtime line)
        if native:
            from ..tiles.native import NativeTileRouter as R
        else:
            from ..tiles import TileRouter as R
        ledger.mark_runtime()
        self.stages = {"runtime": process_memory()}
        t0 = time.perf_counter()
        store = TileStore(Path(spec["package"]))
        kw = {"cache_bytes": int(spec["cache_bytes"]), "ledger": ledger}
        if spec.get("max_states") is not None:
            kw["max_states"] = int(spec["max_states"])
        if native:
            if spec.get("pages"):
                kw["pages"] = spec["pages"]
            if spec.get("library"):
                kw["library"] = spec["library"]
        self.router = R(store, **kw)
        from .ledger import register_router
        self.index_parts = register_router(ledger, self.router)
        self.load_s = time.perf_counter() - t0
        self.info = {"tiles": store.n_tiles, "edges": sum(t["edges"] for t in store.tiles),
                     "package_bytes": sum(t["bytes"] for t in store.tiles)}
        self.stages["loaded"] = process_memory()
        from ..tiles import fileio
        self.file_io_loaded = dict(fileio.STATS)  # package-file reads up to here are load-time reads

    def route(self, o, d, when):
        r = self.router.route(o, d, _departure(when))
        return r.distance_m, r.duration_s

    def stats(self) -> dict:
        r = self.router
        out = {"stages": self.stages, "cache": dict(r.cache.stats), "index": self.index_parts,
               "max_states": getattr(r, "max_states", None)}
        from ..tiles import fileio
        out["file_io"] = {"policy": fileio.policy(), **fileio.STATS}
        # logical package-file bytes read after load (the routing phase), for the logical-vs-physical comparison
        out["file_io_routing"] = {k: fileio.STATS[k] - self.file_io_loaded.get(k, 0) for k in ("reads", "bytes")}
        for k in ("peak_page_bytes", "page_misses", "peak_scratch_bytes"):
            if hasattr(r, k):
                out[k] = getattr(r, k)
        p = getattr(r, "prepared", None)
        if p is not None:
            out["prepared"] = {k: getattr(p, k) for k in ("reads", "bytes_read", "hits", "evictions",
                                                           "transit_reads", "transit_bytes_read", "bound_bytes")
                               if hasattr(p, k)}
        return out


def _end_stage(eng) -> dict:
    eng.stages["end"] = process_memory()
    return eng.stats()


def make_engine(spec: dict, ledger: Ledger):
    kind = spec["engine"]
    if kind == "monolith":
        return _Monolith(spec, ledger)
    if kind in ("tiles", "native-tiles"):
        return _Tiles(spec, ledger, native=kind == "native-tiles")
    raise ValueError(f"engine must be one of {ENGINES}")


def _route_trips(eng, trips, ledger: Ledger) -> list[tuple]:
    out = []
    for i, tid, o, d, when in trips:
        if out and "first_route" not in eng.stages:
            eng.stages["first_route"] = process_memory()
        if o is None:
            out.append((i, None, None, when, 0.0, 0.0))
            continue
        t0, c0 = time.perf_counter(), time.process_time()
        try:
            dist, dur = eng.route(o, d, when)
            err = ""
        except MemoryError:
            raise
        except Exception as e:  # noqa: BLE001 - every failure becomes a counted error row
            dist = dur = None
            err = f"{type(e).__name__}: {e}"[:300]
        out.append((i, dist, dur, err, (time.perf_counter() - t0) * 1e3, (time.process_time() - c0) * 1e3))
        ledger.sample()
    return out


# ---------------------------------------------------------------------------- worker processes
def steady_handshake(spec: dict, ledger_total: int, processes: int, timeout: float = 10.0) -> dict | None:
    """After warm-up, with every process still alive, ask the meter to read the group now (design 8.2 compares
    ledger and meter *after warm-up*, not at a load-time transient). Writes `steady.json` into the spec's
    sync directory and waits for the meter's `steady.ack`. Returns what was compared, or None without a meter."""
    d = spec.get("sync_dir")
    if not d:
        return None
    rec = {"ledger_total": int(ledger_total), "processes": processes}
    tmp = Path(d) / "steady.tmp"
    tmp.write_text(json.dumps(rec))
    os.replace(tmp, Path(d) / "steady.json")
    ack = Path(d) / "steady.ack"
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if ack.exists():
            rec["acked"] = True
            return rec
        time.sleep(0.02)
    rec["acked"] = False
    return rec


def route_start_mark(spec: dict, timeout: float = 5.0) -> dict | None:
    """Before the first route, with every engine loaded, ask the meter to read the group's physical I/O
    counters (cgroup io.stat), so the routing phase's physical reads exclude load-time reads. Only when the
    launcher's meter answers this handshake (`io_marks` in the spec); writes `route_start.json` into the sync
    directory and waits for `route_start.ack`."""
    d = spec.get("sync_dir")
    if not (d and spec.get("io_marks")):
        return None
    tmp = Path(d) / "route_start.tmp"
    tmp.write_text("{}")
    os.replace(tmp, Path(d) / "route_start.json")
    ack, end = Path(d) / "route_start.ack", time.monotonic() + timeout
    while time.monotonic() < end:
        if ack.exists():
            return {"acked": True}
        time.sleep(0.01)
    return {"acked": False}


def _worker(wid: int, spec: dict, tasks, results, quit_event=None) -> None:
    ledger = activate(Ledger(f"worker-{wid}"))
    t0 = time.perf_counter()
    try:
        eng = make_engine(spec, ledger)
    except BaseException as e:  # noqa: BLE001
        results.put(("fatal", wid, f"{type(e).__name__}: {e}"))
        return
    results.put(("ready", wid, eng.load_s, eng.info))
    cpu0 = time.process_time()
    while True:
        chunk = tasks.get()
        if chunk is None:
            break
        ledger.set("io_buffers", "chunk", sum(sys.getsizeof(t) for t in chunk), basis="model(getsizeof)")
        try:
            res = _route_trips(eng, chunk, ledger)
        except MemoryError as e:
            results.put(("fatal", wid, f"MemoryError: {e}"))
            return
        ledger.set("io_buffers", "chunk", 0)
        results.put(("chunk", wid, res))
    stats = _end_stage(eng)
    stats["route_cpu_s"] = round(time.process_time() - cpu0, 3)
    results.put(("done", wid, ledger.report(), stats, process_memory(), time.perf_counter() - t0))
    if quit_event is not None:  # stay resident until the coordinator's steady-state reading is taken
        quit_event.wait(60)


def _recv(q, procs, waiting: set, poll: float = 1.0):
    """The next worker message. A worker in `waiting` that has exited without one becomes ("fatal", w, ...): a
    native abort (e.g. a Rust allocation refused at the Job Object or cgroup limit) kills the process without a
    Python exception, and the coordinator must count that worker instead of waiting for it forever."""
    import queue as _queue
    while True:
        try:
            return q.get(timeout=poll)
        except _queue.Empty:
            pass
        for w in sorted(waiting):
            p = procs[w]
            if not p.is_alive():
                try:                     # a message it sent before exiting is flushed before the process ends
                    return q.get(timeout=poll)
                except _queue.Empty:
                    return ("fatal", w, f"worker {w} exited with code {p.exitcode} without reporting "
                                        "(native abort, e.g. an allocation refused at the memory limit)")


def run(spec: dict) -> dict:
    ledger = activate(Ledger("coordinator"))
    ledger.mark_runtime()
    t_start = time.perf_counter()
    trips = read_trips(spec["trips"], spec.get("limit"))
    ledger.set("io_buffers", "trips", sum(sys.getsizeof(t) for t in trips), basis="model(getsizeof)")
    workers = int(spec.get("workers", 1))
    results: list = [None] * len(trips)
    worker_reports, stats, loads, fatal = [], [], [], []
    info = {}
    steady = schedule = None
    if workers <= 1:
        ledger.owner = "worker-0 (in coordinator)"
        eng = make_engine(spec, ledger)
        loads.append(eng.load_s)
        info = eng.info
        route_mark = route_start_mark(spec)
        t_route = time.perf_counter()
        for r in _route_trips(eng, trips, ledger):
            results[r[0]] = r
        route_wall = time.perf_counter() - t_route
        stats.append(_end_stage(eng))
        ledger.sample()
        steady = steady_handshake(spec, ledger.total, 1)
    else:
        import multiprocessing as mp
        ctx = mp.get_context(spec.get("start_method") or None)
        tasks, resq, quit_event = [ctx.Queue() for _ in range(workers)], ctx.Queue(), ctx.Event()
        procs = [ctx.Process(target=_worker, args=(w, spec, tasks[w], resq, quit_event), daemon=True)
                 for w in range(workers)]
        for p in procs:
            p.start()
        ready, live = 0, []
        waiting = set(range(workers))
        while ready < workers:
            msg = _recv(resq, procs, waiting)
            waiting.discard(msg[1])
            if msg[0] == "fatal":
                fatal.append(msg[2])
                ready += 1
                continue
            ready += 1
            live.append(msg[1])
            loads.append(msg[2])
            info = msg[3]
        route_mark = route_start_mark(spec)
        t_route = time.perf_counter()
        chunk = max(1, int(spec.get("chunk", 500)))
        mode = spec.get("schedule") or "origin"
        sched = ChunkScheduler(order_trips(trips, mode), chunk, workers, affinity=mode == "origin")
        given: dict[int, list] = {w: [] for w in range(workers)}

        def hand_out(w):
            c = sched.next(w)
            if c is not None:
                given[w].extend(t[0] for t in c)
            tasks[w].put(c)
        for w in sorted(live):  # one chunk in flight per worker; the next is sent when its result arrives
            hand_out(w)
        done = len(fatal)
        waiting = set(live)
        while done < workers:
            msg = _recv(resq, procs, waiting)
            if msg[0] in ("done", "fatal"):
                waiting.discard(msg[1])
            if msg[0] == "chunk":
                for r in msg[2]:
                    results[r[0]] = r
                sched.log[msg[1]]["cpu_ms"] += sum(r[5] for r in msg[2])
                hand_out(msg[1])
            elif msg[0] == "done":
                done += 1
                worker_reports.append(msg[2])
                stats.append({"worker": msg[1], **msg[3], "final_process_memory": msg[4], "worker_s": msg[5]})
            elif msg[0] == "fatal":
                done += 1
                fatal.append(msg[2])
        route_wall = time.perf_counter() - t_route
        bounds = package_boundaries(spec.get("package"))
        tiles_of = {w: {origin_tile(trips[i], bounds) for i in idx} - {None} for w, idx in given.items()}
        schedule = {"mode": mode, "chunk": chunk,
                    "workers": {str(w): {**sched.log[w], "cpu_ms": round(sched.log[w]["cpu_ms"], 1),
                                         "origin_tiles": len(tiles_of[w])} for w in range(workers)},
                    "origin_tiles_shared": len(set.intersection(*tiles_of.values())) if bounds and workers else None}
        if not fatal:
            steady = steady_handshake(spec, ledger.total + sum(r["total"] for r in worker_reports), workers + 1)
        quit_event.set()
        for p in procs:
            p.join(30)
    # ---- output, in input order
    ok = err = missing = 0
    lat, cpu = [], []
    lat_all, cpu_all = [], []  # every trip that has a result row: routed, failed and unparsable (0 cost)
    errors: dict[str, int] = {}
    h = hashlib.sha256()
    out_path = spec.get("output")
    f = open(out_path, "w", newline="", encoding="utf-8") if out_path else None
    w = csv.writer(f) if f else None
    if w:
        w.writerow(["id", "distance_m", "duration_s", "error"])
    for t, r in zip(trips, results):
        if r is None:
            missing += 1
            row = [t[1], "", "", "not routed (worker failed)"]
        elif r[3]:
            err += 1
            lat_all.append(r[4])
            cpu_all.append(r[5])
            kind = r[3].split(":")[0]
            errors[kind] = errors.get(kind, 0) + 1
            row = [t[1], "", "", r[3]]
        else:
            ok += 1
            lat.append(r[4])
            cpu.append(r[5])
            lat_all.append(r[4])
            cpu_all.append(r[5])
            row = [t[1], repr(round(r[1], 3)), repr(round(r[2], 3)), ""]
        h.update(",".join(row).encode() + b"\n")
        if w:
            w.writerow(row)
    if f:
        f.close()
    for xs in (lat, cpu, lat_all, cpu_all):
        xs.sort()

    def pct(xs, q):
        return round(xs[min(len(xs) - 1, int(q * len(xs)))], 3) if xs else None

    coord = ledger.report()
    reports = [coord] + worker_reports
    return {
        "engine": spec["engine"], "workers": workers, "trips": len(trips), "routed": ok, "errors": err,
        "not_routed": missing, "error_kinds": errors, "fatal": fatal, "info": info,
        "load_s": [round(x, 3) for x in loads], "route_wall_s": round(route_wall, 3),
        "total_wall_s": round(time.perf_counter() - t_start, 3),
        "latency_ms": {"mean": round(sum(lat) / len(lat), 3) if lat else None, "p50": pct(lat, 0.5),
                       "p95": pct(lat, 0.95), "p99": pct(lat, 0.99), "max": lat[-1] if lat else None},
        "cpu_ms_per_route": {"mean": round(sum(cpu) / len(cpu), 3) if cpu else None, "p50": pct(cpu, 0.5)},
        # over every trip, failures included (design 12: failures are never dropped from the denominator); a
        # trip a failed worker never returned has no figure, so `trips` is then short of the run's trips
        "cpu_ms_all_trips": {"mean": round(sum(cpu_all) / len(cpu_all), 3) if cpu_all else None,
                             "p50": pct(cpu_all, 0.5), "p99": pct(cpu_all, 0.99), "trips": len(cpu_all)},
        "latency_ms_all_trips": {"mean": round(sum(lat_all) / len(lat_all), 3) if lat_all else None,
                                 "p50": pct(lat_all, 0.5), "p99": pct(lat_all, 0.99), "trips": len(lat_all)},
        "route_start_mark": route_mark,
        "output_sha256": h.hexdigest(), "ledger": merge_reports(reports), "steady": steady, "router_stats": stats,
        "schedule": schedule, "balance": balance(stats),
        "coordinator_process_memory": process_memory(),
    }


def balance(stats: list[dict]) -> dict | None:
    """Per-worker load: route CPU seconds and bytes of pages read; ratio = max / mean (1.0 = even)."""
    ws = [s for s in stats if "worker" in s]
    if len(ws) < 2:
        return None

    def spread(vals):
        vals = [v for v in vals if v is not None]
        if len(vals) < 2 or not sum(vals):
            return None
        return round(max(vals) / (sum(vals) / len(vals)), 3)
    cpu = [s.get("route_cpu_s") for s in ws]
    pages = [(s.get("prepared") or {}).get("bytes_read", 0) + (s.get("prepared") or {}).get("transit_bytes_read", 0)
             for s in ws]
    return {"route_cpu_s": cpu, "page_bytes_read": pages, "cpu_max_over_mean": spread(cpu),
            "page_bytes_max_over_mean": spread(pages)}


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    spec = json.loads(Path(argv[0]).read_text())
    try:
        res = run(spec)
        code = 0 if not res["fatal"] else 3
    except MemoryError as e:
        res, code = {"fatal": [f"MemoryError: {e}"]}, 4
    Path(spec["result"]).write_text(json.dumps(res, indent=1, default=str))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
