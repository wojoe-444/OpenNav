"""The measured workload: route a trip CSV on the monolithic engine or a tile package, in 1..N processes.

Run by `opennav tiles measure` inside the meter as ``python -m opennav.measure.workload SPEC.json``. The
coordinator imports only the standard library (no numpy) and, with ``workers > 1``, hands chunks of trips to
workers dynamically (design 9.2); results are written back by trip index so output order and values do not
depend on scheduling.

``worker_mode`` (WP2.2): "processes" (default) runs each worker in its own process, with its own `Ledger`
(the coordinator merges them). "threads" (native tiles only) loads the engine once and runs each worker in a
thread of this process with its own `NativeTileRouter.thread_router`: one interpreter, one bound graph and, by
default (``thread_cache`` "shared"), one page cache whose budget is ``workers x cache_bytes`` (the same total
as N processes, minus nothing: the bound graph is charged once instead of N times). Per-trip CPU is then the
thread's CPU (`time.thread_time`), and package-file read counters, which are per process, are reported once,
under worker 0.

Trip CSV: the `opennav batch` input format (``id,origin_lat,origin_lon,destination_lat,destination_lon,
departure``). Output CSV: ``id,distance_m,duration_s,error``. A failed trip is an error row, never a route.

The coordinator holds trips and results in flat arrays (`TripTable`, `ResultTable`: ~60 B and ~33 B a trip
instead of ~400 B and ~200 B of tuples), and its `io_buffers` ledger line counts their exact bytes.
Timing is reported over every trip with a result row (`cpu_ms_all_trips`, `latency_ms_all_trips`: routed, failed,
unreachable, and unparsable rows at 0 ms) and over routed trips only (`latency_ms`, `cpu_ms_per_route`).
"""
from __future__ import annotations

import bisect
import csv
from array import array
import hashlib
import json
import math
import os
import sys
import time
from collections import deque
from datetime import datetime
from pathlib import Path

from .ledger import AllocatorTrim, Ledger, activate, arrays_nbytes, merge_reports, process_memory
from .schedule import SCHEDULES, BlockScheduler, default_super_tiles, morton_code, od_order, trip_weight  # noqa: F401  (morton_code re-exported)

ENGINES = ("monolith", "tiles", "native-tiles")
WORKER_MODES = ("processes", "threads")

_TRIM: AllocatorTrim | None = None


def allocator_trim() -> AllocatorTrim:
    """This process's allocator trim (`OPENNAV_MALLOC_TRIM`, see `ledger.AllocatorTrim`), made on first use."""
    global _TRIM
    if _TRIM is None:
        _TRIM = AllocatorTrim()
    return _TRIM


# ---------------------------------------------------------------------------- trips
_NO_DEP = 0xFFFFFFFF


class TripTable:
    """Trips, compact: 4 coordinates per trip in one `array('d')`, ids as one UTF-8 buffer with offsets,
    departures as indices into the table of distinct departure strings, and the error text of unparsable rows
    in a dict. Indexing returns the tuple `read_trips` has always produced:
    `(index, id, (lat, lon), (lat, lon), departure_iso)` or `(index, id, None, None, error)`."""

    def __init__(self):
        self.coords = array("d")
        self._ids = bytearray()
        self._id_end = array("Q")
        self._dep = array("I")
        self._dep_text: list[str] = []
        self._dep_index: dict[str, int] = {}
        self.bad: dict[int, str] = {}

    def append(self, tid: str, o, d, when: str) -> None:
        i = len(self._dep)
        self._ids += tid.encode("utf-8")
        self._id_end.append(len(self._ids))
        if o is None:
            self.coords.extend((math.nan,) * 4)
            self._dep.append(_NO_DEP)
            self.bad[i] = when
            return
        self.coords.extend((o[0], o[1], d[0], d[1]))
        k = self._dep_index.get(when)
        if k is None:
            k = self._dep_index[when] = len(self._dep_text)
            self._dep_text.append(when)
        self._dep.append(k)

    def __len__(self) -> int:
        return len(self._dep)

    def id(self, i: int) -> str:
        return self._ids[self._id_end[i - 1] if i else 0:self._id_end[i]].decode("utf-8")

    def points(self, i: int):
        """(origin, destination), or (None, None) for an unparsable row."""
        if self._dep[i] == _NO_DEP:
            return None, None
        c = self.coords
        return (c[4 * i], c[4 * i + 1]), (c[4 * i + 2], c[4 * i + 3])

    def task(self, i: int) -> tuple:
        """What a worker needs to route trip i: the trip tuple without its id."""
        o, d = self.points(i)
        return (i, "", o, d, self.bad[i] if o is None else self._dep_text[self._dep[i]])

    def __getitem__(self, i: int) -> tuple:
        if not -len(self) <= i < len(self):
            raise IndexError(i)
        i %= len(self)
        o, d = self.points(i)
        return (i, self.id(i), o, d, self.bad[i] if o is None else self._dep_text[self._dep[i]])

    def __iter__(self):
        return (self[i] for i in range(len(self)))

    @property
    def nbytes(self) -> int:
        """Bytes held: array buffers exactly, plus the (few) departure and error strings."""
        strings = sum(sys.getsizeof(t) for t in self._dep_text) + sum(sys.getsizeof(t) for t in self.bad.values())
        return (_array_bytes(self.coords) + len(self._ids) + _array_bytes(self._id_end) + _array_bytes(self._dep)
                + strings + 100 * (len(self._dep_text) + len(self.bad)))


def _array_bytes(a) -> int:
    return a.buffer_info()[1] * a.itemsize


def read_trips(path: str, limit: int | None = None) -> TripTable:
    """A `TripTable`; `trips[i]` is `(index, id, (lat, lon), (lat, lon), departure_iso)` or
    `(index, id, None, None, error)` for a row that cannot be parsed."""
    out = TripTable()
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
                out.append(row[pos["id"]], o, d, row[pos["departure"]].strip())
            except (ValueError, IndexError) as e:
                out.append(row[pos["id"]] if len(row) > pos["id"] else str(i), None, None, f"bad row: {e}")
    return out


class ResultTable:
    """Per-trip results by index, compact: a status byte and four float64 columns; error text in a dict."""
    MISSING, OK, ERROR, UNTIMED = 0, 1, 2, 3   # UNTIMED: an unparsable row (an error that was never routed)

    def __init__(self, n: int):
        self.status = array("b", bytes(n))
        z = bytes(8 * n)
        self.distance, self.duration, self.latency_ms, self.cpu_ms = (array("d", z) for _ in range(4))
        self.errors: dict[int, str] = {}

    def put(self, r: tuple, untimed: bool = False) -> None:
        """`r`: `(index, distance_m, duration_s, error, latency_ms, cpu_ms)` as `_route_trips` yields it;
        `untimed`: the trip's row could not be parsed, so it was never routed or timed."""
        i, dist, dur, err, lat, cpu = r
        if err:
            self.errors[i] = err
            self.status[i] = self.UNTIMED if untimed else self.ERROR
        else:
            self.status[i] = self.OK
            self.distance[i], self.duration[i] = dist, dur
        self.latency_ms[i], self.cpu_ms[i] = lat, cpu

    @property
    def nbytes(self) -> int:
        return (sum(_array_bytes(a) for a in (self.status, self.distance, self.duration, self.latency_ms, self.cpu_ms))
                + sum(sys.getsizeof(e) for e in self.errors.values()) + 100 * len(self.errors))


# ---------------------------------------------------------------------------- origin-tile scheduling (design 9.2)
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
        # The engine imports scipy (and, to (re)build a region, pyarrow) on first use; import them here so the
        # runtime line holds every library the monolith uses, as it did when the engine imported them eagerly.
        import scipy.sparse.csgraph  # noqa: F401
        import scipy.spatial  # noqa: F401
        if not spec.get("graph"):
            from ..data import overture  # noqa: F401  (Engine.load: pyarrow + requests)
        self._route = route_summary
        ledger.mark_runtime()  # interpreter + numpy/scipy (+pyarrow) + engine modules, before any data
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
        self.info = {"tiles": store.n_tiles, "edges": int(store.tile_edges.sum()),
                     "package_bytes": int(store.tile_bytes.sum()), "open_s": round(store.open_s, 3)}
        self.stages["loaded"] = process_memory()
        from ..tiles import fileio
        self.file_io_loaded = dict(fileio.STATS)  # package-file reads up to here are load-time reads
        self.file_io_loaded_by_file = {k: list(v) for k, v in fileio.BY_FILE.items()}

    def route(self, o, d, when):
        r = self.router.route(o, d, _departure(when))
        return r.distance_m, r.duration_s

    def stats(self) -> dict:
        r = self.router
        out = {"stages": self.stages, "cache": dict(r.cache.stats), "index": self.index_parts,
               "max_states": getattr(r, "max_states", None)}
        if getattr(r, "path_guard", None) is not None:
            out["path_guard"] = r.path_guard.stats()
        from ..tiles import fileio
        out["file_io"] = {"policy": fileio.policy(), **fileio.STATS}
        # logical package-file bytes read after load (the routing phase), for the logical-vs-physical comparison
        out["file_io_routing"] = {k: fileio.STATS[k] - self.file_io_loaded.get(k, 0) for k in ("reads", "bytes")}
        out["file_io_routing"]["by_file"] = fileio.by_file_since(getattr(self, "file_io_loaded_by_file", {}))
        for k in ("peak_page_bytes", "page_misses", "peak_scratch_bytes"):
            if hasattr(r, k):
                out[k] = getattr(r, k)
        p = getattr(r, "prepared", None)
        if p is not None:
            out["prepared"] = {k: getattr(p, k) for k in ("reads", "bytes_read", "hits", "evictions",
                                                           "transit_reads", "transit_bytes_read", "bound_bytes")
                               if hasattr(p, k)}
        return out


class _TileThread(_Tiles):
    """A worker thread's engine (thread mode): its own `thread_router` of the loaded engine's router, sharing
    the store, the bound graph and (with a shared cache) the page cache."""

    def __init__(self, owner: _Tiles, router, load_s: float):
        self.router = router
        self.stages = {"runtime": owner.stages["runtime"], "loaded": process_memory()}
        self.index_parts = owner.index_parts
        self.load_s = load_s
        self.info = owner.info
        self.file_io_loaded, self.file_io_loaded_by_file = {}, {}  # per-process counters: reported by worker 0


def thread_engines(spec: dict, ledger: Ledger, workers: int) -> tuple[list, dict]:
    """Thread mode: the engine loaded once, plus one `_TileThread` per further worker. Returns (engines, info)."""
    if spec["engine"] != "native-tiles":
        raise ValueError("worker_mode 'threads' needs the native-tiles engine (the Python engines hold the GIL)")
    cache = spec.get("thread_cache") or "shared"
    if cache not in ("shared", "own"):
        raise ValueError("thread_cache must be 'shared' or 'own'")
    shared = cache == "shared"
    # one budget for every thread: the same total as `workers` processes of `cache_bytes` each
    owner = make_engine(dict(spec, cache_bytes=int(spec["cache_bytes"]) * workers) if shared else spec, ledger)
    engines = [owner]
    for _ in range(1, workers):
        t0 = time.perf_counter()
        r = owner.router.thread_router(shared_cache=True) if shared else owner.router.thread_router()
        engines.append(_TileThread(owner, r, time.perf_counter() - t0))
    from ..tiles import fileio
    # reads made while the thread routers opened (snap block directories) are load-time reads too
    owner.file_io_loaded, owner.file_io_loaded_by_file = fileio.snapshot()
    prepared = owner.router.prepared
    info = {"thread_cache": cache, "page_budget": owner.router.page_budget,
            "cache_bytes_total": int(spec["cache_bytes"]) * workers if shared else None}
    if prepared is not None:
        info["eviction_policy"] = prepared.cache.policy
    return engines, info


def run_threads(engines: list, trips: "TripTable", results: "ResultTable", sched, ledger: Ledger) -> dict:
    """Route the schedule's pieces with one thread per engine (`engines[w]` is worker w's). Results are written
    by trip index as each trip finishes, so order and values do not depend on the threads. A thread that fails
    outside a trip (a `MemoryError`, or a bug) stops and is reported in `fatal`; the trips of its piece it had
    not finished stay "not routed", and the other threads take the rest of the schedule. A native abort ends
    the whole process: the meter then reports a run without a result, as for any crashed workload.
    Returns {route_cpu_s, given, fatal, wall_s}."""
    import threading
    workers = len(engines)
    lock = threading.Lock()
    given: dict[int, array] = {w: array("I") for w in range(workers)}
    route_cpu = [0.0] * workers
    fatal: list[str] = []
    bad = trips.bad

    def body(w: int) -> None:
        eng, c0 = engines[w], time.thread_time()
        try:
            while True:
                with lock:
                    piece = sched.next(w)
                    if piece is not None:
                        given[w].extend(piece)
                if piece is None:
                    break
                chunk = [trips.task(i) for i in piece]
                ledger.set("io_buffers", ("chunk", w), sum(_deep_size(t) for t in chunk),
                           basis="model(getsizeof, nested)")
                cpu = 0.0
                for r in _iter_routes(eng, chunk, ledger, clock=time.thread_time):
                    with lock:
                        results.put(r, r[0] in bad)
                    cpu += r[5]
                with lock:
                    sched.log[w]["cpu_ms"] += cpu
                ledger.set("io_buffers", ("chunk", w), 0)
        except BaseException as e:  # noqa: BLE001 - a failed thread is counted, never waited for
            with lock:
                fatal.append(f"thread {w}: {type(e).__name__}: {e}"[:300])
        finally:
            route_cpu[w] = time.thread_time() - c0

    t0 = time.perf_counter()
    threads = [threading.Thread(target=body, args=(w,), name=f"route-{w}", daemon=True) for w in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return {"route_cpu_s": route_cpu, "given": given, "fatal": fatal, "wall_s": time.perf_counter() - t0}


def _end_stage(eng) -> dict:
    eng.stages["end"] = process_memory()
    out = eng.stats()
    out["allocator_trim"] = allocator_trim().stats()
    return out


def make_engine(spec: dict, ledger: Ledger):
    kind = spec["engine"]
    if kind == "monolith":
        return _Monolith(spec, ledger)
    if kind in ("tiles", "native-tiles"):
        return _Tiles(spec, ledger, native=kind == "native-tiles")
    raise ValueError(f"engine must be one of {ENGINES}")


def _iter_routes(eng, trips, ledger: Ledger, clock=time.process_time):
    """Route each `(index, id, origin, destination, departure)`; yield `(index, distance_m, duration_s, error,
    latency_ms, cpu_ms)`. An unparsable row yields its error with zero (untimed) latency and CPU. `clock`: the
    CPU clock (`time.thread_time` for worker threads: process CPU would count every thread)."""
    trim = allocator_trim()
    first = True
    for i, _tid, o, d, when in trips:
        if not first and "first_route" not in eng.stages:
            eng.stages["first_route"] = process_memory()
        first = False
        if o is None:
            yield (i, None, None, when, 0.0, 0.0)
            continue
        t0, c0 = time.perf_counter(), clock()
        try:
            dist, dur = eng.route(o, d, when)
            err = ""
        except MemoryError:
            raise
        except Exception as e:  # noqa: BLE001 - every failure becomes a counted error row
            dist = dur = None
            err = f"{type(e).__name__}: {e}"[:300]
        row = (i, dist, dur, err, (time.perf_counter() - t0) * 1e3, (clock() - c0) * 1e3)
        trim.note_trip()  # outside the trip's own timing; in the run's wall and routing CPU
        yield row
        ledger.sample()


def _route_trips(eng, trips, ledger: Ledger) -> list[tuple]:
    return list(_iter_routes(eng, trips, ledger))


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


def _deep_size(obj) -> int:
    """sys.getsizeof of a tuple and everything nested in it (trip and result tuples)."""
    if isinstance(obj, tuple):
        return sys.getsizeof(obj) + sum(_deep_size(x) for x in obj)
    return sys.getsizeof(obj)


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
        ledger.set("io_buffers", "chunk", sum(_deep_size(t) for t in chunk), basis="model(getsizeof, nested)")
        try:
            res = _route_trips(eng, chunk, ledger)
        except MemoryError as e:
            results.put(("fatal", wid, f"MemoryError: {e}"))
            return
        ledger.set("io_buffers", "chunk", 0)
        results.put(("chunk", wid, res))
    allocator_trim().before_steady()  # this worker's part of the coordinator's steady reading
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


def _timing(xs: array) -> dict:
    """Mean, percentiles and total (ms) of one timing column; `trips` is the denominator."""
    v = sorted(xs)

    def pct(q):
        return round(v[min(len(v) - 1, int(q * len(v)))], 3) if v else None
    return {"trips": len(v), "mean": round(sum(v) / len(v), 3) if v else None, "p50": pct(0.5), "p95": pct(0.95),
            "p99": pct(0.99), "max": round(v[-1], 3) if v else None, "total_s": round(sum(v) / 1e3, 3)}


class _Points:
    """`trips.points(i)` as a sequence, so the scheduler reads coordinates without a list of tuples."""
    def __init__(self, trips: TripTable):
        self.trips = trips

    def __len__(self) -> int:
        return len(self.trips)

    def __getitem__(self, i: int):
        return self.trips.points(i)


def make_schedule(trips: TripTable, mode: str, workers: int, chunk: int, package: str | None = None,
                  super_tiles: int | None = None, blocks: int | None = None):
    """(scheduler, info). Every scheduler's `next(w)` returns a list of trip indices or None."""
    if mode == "od":
        super_tiles = int(super_tiles or default_super_tiles())
        bounds = package_boundaries(package)
        points = _Points(trips)
        weights = array("d", (trip_weight(*points[i]) for i in range(len(trips))))
        order = array("I", od_order(points, bounds, super_tiles=super_tiles))
        sched = BlockScheduler(order, workers, chunk, weights, blocks=blocks)
        return sched, {"super_tiles": super_tiles if bounds else None, "blocks": len(sched.block_weight),
                       "supercell": "package tiles" if bounds else "morton cell"}
    if mode not in SCHEDULES:
        raise ValueError(f"schedule must be one of {SCHEDULES}")
    if mode == "origin":  # as `order_trips(trips, "origin")`, without materialising the trip tuples
        def key(i):
            o = trips.points(i)[0]
            return (0, morton_code(*o), i) if o is not None else (1, 0, i)
        order = sorted(range(len(trips)), key=key)
    else:
        order = list(range(len(trips)))
    return ChunkScheduler(order, chunk, workers, affinity=mode == "origin"), {}


def run(spec: dict) -> dict:
    ledger = activate(Ledger("coordinator"))
    ledger.mark_runtime()
    t_start = time.perf_counter()
    trips = read_trips(spec["trips"], spec.get("limit"))
    n = len(trips)
    results = ResultTable(n)
    ledger.set("io_buffers", "trips", trips.nbytes, basis="nbytes(arrays)+model(strings)")
    ledger.set("io_buffers", "results", results.nbytes, basis="nbytes(arrays)+model(strings)")
    workers = int(spec.get("workers", 1))
    mode = spec.get("worker_mode") or "processes"
    if mode not in WORKER_MODES:
        raise ValueError(f"worker_mode must be one of {WORKER_MODES}")
    worker_reports, stats, loads, fatal = [], [], [], []
    info = {}
    steady = schedule = threads_info = None
    given = None
    if workers > 1 and mode == "threads":
        ledger.owner = f"{workers} worker threads (in coordinator)"
        t_load = time.perf_counter()
        engines, threads_info = thread_engines(spec, ledger, workers)
        threads_info["load_s"] = round(time.perf_counter() - t_load, 3)
        loads = [e.load_s for e in engines]
        info = engines[0].info
        chunk = max(1, int(spec.get("chunk", 500)))
        sched_mode = spec.get("schedule") or "od"
        t_plan = time.perf_counter()
        sched, sched_info = make_schedule(trips, sched_mode, workers, chunk, spec.get("package"),
                                          spec.get("super_tiles"), spec.get("blocks"))
        sched_info["plan_s"] = round(time.perf_counter() - t_plan, 3)
        route_mark = route_start_mark(spec)
        t_route = time.perf_counter()
        out = run_threads(engines, trips, results, sched, ledger)
        route_wall = time.perf_counter() - t_route
        fatal, given = out["fatal"], out["given"]
        from ..tiles import fileio
        for w, eng in enumerate(engines):
            s = {"worker": w, "thread": True, **_end_stage(eng), "route_cpu_s": round(out["route_cpu_s"][w], 3)}
            if w:  # package-file counters are per process: reported once, under worker 0
                s["file_io_routing"] = {"reads": 0, "bytes": 0, "by_file": {},
                                        "scope": "counted under worker 0 (one process)"}
                s.pop("file_io", None)
            else:
                s["file_io_routing"]["scope"] = "the whole process (all threads)"
            stats.append(s)
        cache = getattr(getattr(engines[0].router, "prepared", None), "cache", None)
        if cache is not None:
            threads_info.update(page_cache_resident=cache.total, duplicate_reads=cache.duplicate_reads,
                                routers_on_cache=len(cache.users))
        threads_info["file_io_policy"] = fileio.policy()
        ledger.set("io_buffers", "results", results.nbytes, basis="nbytes(arrays)+model(strings)")
        ledger.sample()
        if not fatal:
            allocator_trim().before_steady()
            steady = steady_handshake(spec, ledger.total, 1)
        schedule = _schedule_report(trips, sched, sched_mode, chunk, sched_info, given, spec, workers)
    elif workers <= 1:
        ledger.owner = "worker-0 (in coordinator)"
        eng = make_engine(spec, ledger)
        loads.append(eng.load_s)
        info = eng.info
        route_mark = route_start_mark(spec)
        t_route = time.perf_counter()
        for r in _iter_routes(eng, trips, ledger):
            results.put(r, r[0] in trips.bad)
        route_wall = time.perf_counter() - t_route
        stats.append(_end_stage(eng))
        ledger.set("io_buffers", "results", results.nbytes, basis="nbytes(arrays)+model(strings)")
        ledger.sample()
        allocator_trim().before_steady()
        steady = steady_handshake(spec, ledger.total, 1)
    else:
        import multiprocessing as mp
        ctx = mp.get_context(spec.get("start_method") or None)
        tasks, resq, quit_event = [ctx.Queue() for _ in range(workers)], ctx.Queue(), ctx.Event()
        procs = [ctx.Process(target=_worker, args=(w, spec, tasks[w], resq, quit_event), daemon=True)
                 for w in range(workers)]
        for p in procs:
            p.start()
        # plan while the workers load their engines (seconds), so the plan costs no route wall time
        t_plan = time.perf_counter()
        chunk = max(1, int(spec.get("chunk", 500)))
        sched_mode = spec.get("schedule") or "od"
        sched, sched_info = make_schedule(trips, sched_mode, workers, chunk, spec.get("package"),
                                          spec.get("super_tiles"), spec.get("blocks"))
        sched_info["plan_s"] = round(time.perf_counter() - t_plan, 3)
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
        given: dict[int, array] = {w: array("I") for w in range(workers)}

        def hand_out(w):
            c = sched.next(w)
            if c is not None:
                given[w].extend(c)
                c = [trips.task(i) for i in c]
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
                    results.put(r, r[0] in trips.bad)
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
        ledger.set("io_buffers", "results", results.nbytes, basis="nbytes(arrays)+model(strings)")
        schedule = _schedule_report(trips, sched, sched_mode, chunk, sched_info, given, spec, workers)
        if not fatal:
            allocator_trim().before_steady()
            steady = steady_handshake(spec, ledger.total + sum(r["total"] for r in worker_reports), workers + 1)
        quit_event.set()
        for p in procs:
            p.join(30)
    # ---- output, in input order, streamed from the result columns
    ok = err = missing = 0
    errors: dict[str, int] = {}
    h = hashlib.sha256()
    out_path = spec.get("output")
    f = open(out_path, "w", newline="", encoding="utf-8") if out_path else None
    w = csv.writer(f) if f else None
    if w:
        w.writerow(["id", "distance_m", "duration_s", "error"])
    st = results.status
    for i in range(n):
        s_i = st[i]
        if s_i == ResultTable.MISSING:
            missing += 1
            row = [trips.id(i), "", "", "not routed (worker failed)"]
        elif s_i == ResultTable.OK:
            ok += 1
            row = [trips.id(i), repr(round(results.distance[i], 3)), repr(round(results.duration[i], 3)), ""]
        else:
            err += 1
            e = results.errors[i]
            kind = e.split(":")[0]
            errors[kind] = errors.get(kind, 0) + 1
            row = [trips.id(i), "", "", e]
        h.update(",".join(row).encode() + b"\n")
        if w:
            w.writerow(row)
    if f:
        f.close()
    # Denominators (design 12: failures are never dropped): every trip with a result row (routed, failed,
    # unreachable, and unparsable rows at 0 ms), and routed trips only. A trip a failed worker never returned has
    # no figure, so `trips` of the all-trips figures is then short of the run's trips.
    rows = [i for i in range(n) if st[i] != ResultTable.MISSING]
    ok_idx = [i for i in rows if st[i] == ResultTable.OK]
    lat_all = _timing(array("d", (results.latency_ms[i] for i in rows)))
    cpu_all = _timing(array("d", (results.cpu_ms[i] for i in rows)))
    lat_ok = _timing(array("d", (results.latency_ms[i] for i in ok_idx)))
    cpu_ok = _timing(array("d", (results.cpu_ms[i] for i in ok_idx)))
    del rows, ok_idx

    coord = ledger.report()
    reports = [coord] + worker_reports
    return {
        "engine": spec["engine"], "workers": workers,
        "worker_mode": mode if workers > 1 else "single process", "threads": threads_info,
        "trips": n, "routed": ok, "errors": err,
        "not_routed": missing, "error_kinds": errors, "fatal": fatal, "info": info,
        "load_s": [round(x, 3) for x in loads], "route_wall_s": round(route_wall, 3),
        "total_wall_s": round(time.perf_counter() - t_start, 3),
        "latency_ms": lat_ok, "cpu_ms_per_route": cpu_ok,
        "cpu_ms_all_trips": cpu_all, "latency_ms_all_trips": lat_all,
        "route_start_mark": route_mark,
        "output_sha256": h.hexdigest(), "ledger": merge_reports(reports), "steady": steady, "router_stats": stats,
        "schedule": schedule, "balance": balance(stats),
        "allocator_trim": allocator_trim().stats(),
        "coordinator_process_memory": process_memory(),
    }


def _schedule_report(trips, sched, mode, chunk, sched_info, given, spec, workers) -> dict:
    bounds = package_boundaries(spec.get("package"))

    def tiles_of(idx, end):
        out = set()
        for i in idx:
            p = trips.points(i)[end]
            if p is not None and bounds is not None:
                out.add(bisect.bisect_right(bounds, morton_code(*p)))
        return out
    otiles = {w: tiles_of(idx, 0) for w, idx in given.items()}
    dtiles = {w: tiles_of(idx, 1) for w, idx in given.items()}
    return {"mode": mode, "chunk": chunk, **sched_info,
            "workers": {str(w): {**sched.log[w], "cpu_ms": round(sched.log[w]["cpu_ms"], 1),
                                 **({"est_weight": round(sched.log[w]["est_weight"], 1)}
                                    if "est_weight" in sched.log[w] else {}),
                                 "origin_tiles": len(otiles[w]), "destination_tiles": len(dtiles[w])}
                        for w in range(workers)},
            "origin_tiles_shared": len(set.intersection(*otiles.values())) if bounds and workers else None,
            "destination_tiles_shared": len(set.intersection(*dtiles.values())) if bounds and workers else None}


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
