"""Route many trips over a tile package with 1..N worker processes (design 9.2, parity test P6).

Trips are ordered and cut into chunks *before* dispatch; workers take chunks dynamically, and every result is
written back by trip index. The default order "od" is the shared two-level OD-locality schedule
(`opennav.measure.schedule`: origin supercells of package tiles, destinations swept inside each, pieces capped
by estimated cost and guided towards the end); "tile" (by origin tile, fixed chunks), "input" and "random" remain. Output
order and values therefore do not depend on the number of workers, on scheduling or on the worker mode:
`digest()` of the results is the bitwise check (G5).

`worker_mode="processes"` (default): each worker process owns its own store, cache and router; nothing is
shared but read-only files. `worker_mode="threads"` (native routers only, WP2.2): one router is loaded in
this process and each worker thread routes with its own `thread_router` of it, sharing the store, the bound
graph and one page cache of `workers x cache_bytes` (native calls release the GIL).

A trip that cannot be routed is a counted outcome (`status` = `no-road` or `unreachable`), never
dropped. Any other error aborts the batch.
"""
from __future__ import annotations

import hashlib
import multiprocessing
import random
import struct
from datetime import datetime
from pathlib import Path

_ROUTER = None


def _make_router(root, native, pages, cache_bytes, library, params):
    from .store import TileStore
    store = TileStore(Path(root))
    if native:
        from .native import NativeTileRouter
        return NativeTileRouter(store, params, cache_bytes=cache_bytes, pages=pages, library=library)
    from .router import TileRouter
    return TileRouter(store, params, cache_bytes=cache_bytes)


def _init(config):
    global _ROUTER
    _ROUTER = _make_router(**config)


def _route_one(router, trip):
    from .keys import SnapError
    origin, destination, departure, traffic = trip
    when = None if departure is None else datetime.fromisoformat(departure)
    try:
        src, dst = router.snap(*origin), router.snap(*destination)
    except SnapError:
        return dict(status="no-road")
    try:
        route = router.search(src, dst, when, traffic)
    except SnapError:
        return dict(status="unreachable", tie=bool(src.tie or dst.tie))
    return dict(status="ok", keys=[int(e.key) for e in route.edges], cost=route.cost, distance_m=route.distance_m,
                duration_s=route.duration_s, start_frac=route.start_frac, end_frac=route.end_frac,
                tie=bool(src.tie or dst.tie))


def _run_chunk(chunk):
    return [(index, _route_one(_ROUTER, trip)) for index, trip in chunk]


def plan_chunks(store, trips, chunk=500, order="od", seed=0, workers=1):
    """Chunks of `(index, trip)`. `order`: "od" (two-level OD locality, weight-capped guided chunks for
    `workers`), "tile" (by origin tile, then index), "input", or "random" (fixed chunks of `chunk`)."""
    if order == "od":
        from ..measure.schedule import od_order, plan_pieces, trip_weight
        points = [(t[0], t[1]) for t in trips]
        bounds = [int(b) for b in store.boundaries]
        pieces = plan_pieces(od_order(points, bounds), chunk, [trip_weight(o, d) for o, d in points], workers)
        return [[(i, trips[i]) for i in piece] for piece in pieces]
    indexed = list(enumerate(trips))
    if order == "tile":
        indexed.sort(key=lambda it: (store.tile_of_point(*it[1][0]), it[0]))
    elif order == "random":
        random.Random(seed).shuffle(indexed)
    elif order != "input":
        raise ValueError(f"order must be 'od', 'tile', 'input' or 'random', not {order!r}")
    return [indexed[i:i + chunk] for i in range(0, len(indexed), chunk)]


def _route_threads(config, chunks, workers):
    """Every chunk, routed by `workers` threads of this process (one thread router each), in plan order."""
    import threading
    config = dict(config, cache_bytes=config["cache_bytes"] * workers)   # one cache, the same total budget
    owner = _make_router(**config)
    routers = [owner] + [owner.thread_router(shared_cache=True) for _ in range(workers - 1)]
    lock, pending, done, errors = threading.Lock(), list(reversed(chunks)), [], []

    def body(router):
        try:
            while True:
                with lock:
                    if errors or not pending:
                        return
                    piece = pending.pop()
                part = [(index, _route_one(router, trip)) for index, trip in piece]
                with lock:
                    done.append(part)
        except BaseException as error:  # noqa: BLE001 - re-raised in the caller, as a pool would
            with lock:
                errors.append(error)

    threads = [threading.Thread(target=body, args=(r,), name=f"route-{w}") for w, r in enumerate(routers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if errors:
        raise errors[0]
    return done


def route_trips(root, trips, *, workers=1, native=True, pages=None, cache_bytes=32_000_000, library=None,
                params=None, chunk=500, order="od", seed=0, worker_mode="processes"):
    """`trips`: [((lat, lon), (lat, lon), departure ISO string or None, traffic bool)]. Returns one result dict
    per trip, in input order. `workers=1` runs in this process with the same chunk plan. `params`: the cost
    parameters every worker uses (default `Params.load()` in each worker). `worker_mode`: "processes" or
    "threads" (native routers with prepared pages only; see the module docstring)."""
    from .store import TileStore
    if workers < 1 or chunk < 1:
        raise ValueError("workers and chunk must be positive")
    if worker_mode not in ("processes", "threads"):
        raise ValueError("worker_mode must be 'processes' or 'threads'")
    if worker_mode == "threads" and workers > 1 and not (native and pages is not None):
        raise ValueError("worker_mode 'threads' needs native routers with prepared pages")
    config = dict(root=str(root), native=native, pages=None if pages is None else str(pages),
                  cache_bytes=int(cache_bytes), library=None if library is None else str(library), params=params)
    chunks = plan_chunks(TileStore(Path(root)), trips, chunk, order, seed, workers)
    results = [None] * len(trips)
    if workers > 1 and worker_mode == "threads":
        done = _route_threads(config, chunks, workers)
    elif workers == 1:
        global _ROUTER
        saved, _ROUTER = _ROUTER, _make_router(**config)
        try:
            done = [_run_chunk(c) for c in chunks]
        finally:
            _ROUTER = saved
    else:
        context = multiprocessing.get_context("spawn")  # same start method on every platform
        with context.Pool(workers, initializer=_init, initargs=(config,)) as pool:
            done = list(pool.imap_unordered(_run_chunk, chunks))
    for part in done:
        for index, result in part:
            results[index] = result
    return results


def digest(results) -> str:
    """SHA-256 over every result's status, edge keys and the exact bits of every float."""
    h = hashlib.sha256()
    for r in results:
        h.update(r["status"].encode() + b"\0")
        if r["status"] == "ok":
            h.update(struct.pack(f"<{len(r['keys'])}Q", *r["keys"]))
            h.update(struct.pack("<5d", r["cost"], r["distance_m"], r["duration_s"], r["start_frac"], r["end_frac"]))
    return h.hexdigest()
