#!/usr/bin/env python3
"""Cost of a private traffic overlay (#78) on a generated grid. Offline, no region data.

    python benchmarks/overlay_benchmark.py --grid 160 --trips 30 --entries 200

Builds an N x N street grid (arterials every 8th line) as a RoadGraph in memory, then routes the
same random trips (a) on the shared engine and (b) through `route_with_overlay` with a mixed
overlay (closures, time costs, observations at the departure). Reports per-trip wall time, the
one-time road resolution cost, the peak extra Python memory of one overlay query (tracemalloc),
and confirms the shared engine's arrays are bit-identical afterwards.
"""
from __future__ import annotations

import argparse
import json
import random
import time
import tracemalloc
from datetime import datetime

import numpy as np

from opennav import overlay as ov
from opennav.engine import Engine
from opennav.engine.graph import PRIMARY, RESIDENTIAL, RoadGraph, bearing, haversine
from opennav.engine.overlay import OverlayIndex
from opennav.models import RouteRequest
from opennav.providers.opennav_local import OpenNavProvider

STEP = 0.002  # degrees between grid lines (~220 m)
WHEN = datetime(2026, 12, 16, 8, 0)


def grid(n: int) -> RoadGraph:
    ij = np.arange(n * n)
    i, j = ij // n, ij % n
    lat, lon = 0.01 + i * STEP, 0.01 + j * STEP
    a = np.r_[ij[j < n - 1], ij[i < n - 1]]
    b = np.r_[ij[j < n - 1] + 1, ij[i < n - 1] + n]
    major = np.r_[(i[j < n - 1] % 8 == 0), (j[i < n - 1] % 8 == 0)]
    src, dst = np.r_[a, b], np.r_[b, a]
    cls = np.where(np.r_[major, major], PRIMARY, RESIDENTIAL).astype(np.int64)
    m = len(src)
    geom = np.empty((2 * m, 2))
    geom[0::2] = np.c_[lat[src], lon[src]]
    geom[1::2] = np.c_[lat[dst], lon[dst]]
    start, end = geom[0::2], geom[1::2]
    seg = np.r_[np.arange(len(a)), np.arange(len(a))]
    return RoadGraph(
        node_lat=lat, node_lon=lon, src=src, dst=dst,
        length_m=haversine(start[:, 0], start[:, 1], end[:, 0], end[:, 1]), cls=cls,
        flags=np.zeros(m, dtype=np.int64), speed_limit_kph=np.where(cls == PRIMARY, 64.0, 40.0),
        name_idx=np.full(m, -1), ref_idx=np.full(m, -1), seg_idx=seg, piece_idx=np.zeros(m, dtype=np.int64),
        forward=np.r_[np.ones(len(a), bool), np.zeros(len(a), bool)], geom_off=np.arange(0, 2 * m + 1, 2),
        geom=geom, bearing_start=bearing(start[:, 0], start[:, 1], end[:, 0], end[:, 1]),
        bearing_end=bearing(end[:, 0], end[:, 1], start[:, 0], start[:, 1]))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--grid", type=int, default=120)
    ap.add_argument("--trips", type=int, default=20)
    ap.add_argument("--entries", type=int, default=150)
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args(argv)
    rng = random.Random(args.seed)
    n = args.grid
    t0 = time.perf_counter()
    eng = Engine(grid(n))
    build_s = time.perf_counter() - t0

    def pt(x, y):
        return 0.01 + y * STEP, 0.01 + (x + 0.5) * STEP  # mid-block on an east-west street

    src = ov.Provenance("benchmark", "manual")
    entries = []
    for k in range(args.entries):
        road = ov.Road(at=pt(rng.randrange(n - 1), rng.randrange(n)), max_snap_m=5)
        entries.append([ov.Closure(road, src),
                        ov.TimeCost(road, src, multiplier=1.5, extra_s=20.0),
                        ov.SpeedObservation(road, 12.0, src)][k % 3])
    overlay = ov.TrafficOverlay("benchmark", entries)
    t0 = time.perf_counter()
    index = OverlayIndex.build(eng, overlay)
    index_s = time.perf_counter() - t0

    closed_at = {e.road.at for e in entries if isinstance(e, ov.Closure)}

    def open_pt():
        while (p := pt(rng.randrange(n - 1), rng.randrange(n))) in closed_at:
            pass
        return p
    trips = [(open_pt(), open_pt()) for _ in range(args.trips)]
    reqs = [RouteRequest(f"{o[0]},{o[1]}", f"{d[0]},{d[1]}", departure=WHEN) for o, d in trips]
    before = (eng.model.free_time.copy(), eng.router.turn_route.copy(), eng.model.edge_times(WHEN).copy())

    prov = OpenNavProvider()
    t0 = time.perf_counter()
    plain = [prov.route_points(eng, r, o, d) for r, (o, d) in zip(reqs, trips)]
    plain_s = (time.perf_counter() - t0) / len(reqs)

    import opennav.engine.overlay as eo
    t0 = time.perf_counter()
    out = []
    for r in reqs:
        view = eo.overlay_engine(eng, overlay, WHEN, index=index)
        o, d = (tuple(map(float, s.split(","))) for s in (r.origin, r.destination))
        out.append(prov.route_points(view, r, o, d))
    overlay_s = (time.perf_counter() - t0) / len(reqs)
    full = ov.route_with_overlay(eng, reqs[0], overlay)  # with per-entry attribution (rebuilds index)

    tracemalloc.start()
    view = eo.overlay_engine(eng, overlay, WHEN, index=index)
    prov.route_points(view, reqs[0], *trips[0])
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    tracemalloc.start()
    prov.route_points(eng, reqs[0], *trips[0])
    peak_plain = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()

    unchanged = (np.array_equal(before[0], eng.model.free_time) and np.array_equal(before[1], eng.router.turn_route)
                 and np.array_equal(before[2], eng.model.edge_times(WHEN)))
    slower = sum(b.best.duration_s > a.best.duration_s + 1e-9 for a, b in zip(plain, out))
    print(json.dumps({
        "grid": f"{n}x{n}", "edges": int(eng.graph.n_edges), "turn_arcs": int(len(eng.router.t_in)),
        "entries": len(entries), "closures": sum(isinstance(e, ov.Closure) for e in entries),
        "engine_build_s": round(build_s, 2), "index_build_s": round(index_s, 3),
        "plain_ms_per_trip": round(plain_s * 1000, 1), "overlay_ms_per_trip": round(overlay_s * 1000, 1),
        "peak_python_bytes_plain_query": peak_plain, "peak_python_bytes_overlay_query": peak,
        "trips_slower_with_overlay": slower, "trips": len(reqs),
        "first_trip_estimates_s": {k: round(getattr(full.routes[0], k), 1)
                                   for k in ("free_flow_s", "modeled_s", "overlay_s")},
        "shared_engine_unchanged": unchanged,
    }, indent=2))
    return 0 if unchanged else 1


if __name__ == "__main__":
    raise SystemExit(main())
