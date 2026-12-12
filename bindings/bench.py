"""Offline micro-benchmark and cross-check for the in-process bindings (#64).

Builds a synthetic jittered grid line graph in memory (no files, no network), then times
Graph/Router construction, per-call `route`, batched `route_many` and, if SciPy is installed, a
SciPy line-graph Dijkstra baseline over the same pairs. Every routed answer is cross-checked: exact
vs overlay must agree, and with whole-edge snaps the binding's cost must equal
`edge_time[src] + scipy_distance(src -> dst)`.

    python bindings/bench.py --nx 100 --ny 100 --pairs 500

Numbers are wall clock on whatever machine runs it: indicative only, not a #52 acceptance run.
"""
from __future__ import annotations

import argparse
import math
import platform
import random
import time

from opennav import accel as on  # the bundled extension, else a standalone opennav_native build


def grid(nx: int, ny: int, seed: int):
    rng = random.Random(seed)
    lat = [y * 0.001 + rng.uniform(-2e-4, 2e-4) for y in range(ny) for x in range(nx)]
    lon = [x * 0.001 + rng.uniform(-2e-4, 2e-4) for y in range(ny) for x in range(nx)]
    tail, head = [], []
    for y in range(ny):
        for x in range(nx):
            u = y * nx + x
            for dx, dy in ((1, 0), (0, 1)):
                if x + dx < nx and y + dy < ny:
                    v = (y + dy) * nx + (x + dx)
                    tail += [u, v]
                    head += [v, u]
    length = [math.dist((lat[a], lon[a]), (lat[b], lon[b])) * 111_000 for a, b in zip(tail, head)]
    speed = [rng.choice((8.0, 13.0, 20.0)) for _ in tail]
    edge_time = [m / s for m, s in zip(length, speed)]
    out_of = {}
    for e, t in enumerate(tail):
        out_of.setdefault(t, []).append(e)
    arc_in, arc_out, arc_cost, arc_real = [], [], [], []
    for e in range(len(tail)):
        for o in out_of.get(head[e], []):
            if head[o] == tail[e]:
                continue  # no U-turns
            turn = rng.choice((0.0, 2.0, 8.0))
            arc_in.append(e)
            arc_out.append(o)
            arc_cost.append(turn + edge_time[o])
            arc_real.append(turn)
    return (lat, lon, tail, head, length, arc_in, arc_out), (edge_time, arc_cost, arc_real)


def tiles_of(lat, lon, tail, k: int):
    lo_a, hi_a, lo_o, hi_o = min(lat), max(lat), min(lon), max(lon)

    def cell(n):
        cy = min(k - 1, int((lat[n] - lo_a) / (hi_a - lo_a + 1e-12) * k))
        cx = min(k - 1, int((lon[n] - lo_o) / (hi_o - lo_o + 1e-12) * k))
        return cy * k + cx

    return [cell(t) for t in tail]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--nx", type=int, default=100)
    ap.add_argument("--ny", type=int, default=100)
    ap.add_argument("--pairs", type=int, default=500)
    ap.add_argument("--tiles", type=int, default=8, help="k for a k x k overlay grid")
    ap.add_argument("--seed", type=int, default=64)
    a = ap.parse_args()

    t0 = time.perf_counter()
    cols, (edge_time, arc_cost, arc_real) = grid(a.nx, a.ny, a.seed)
    t_gen = time.perf_counter() - t0
    n = len(cols[2])
    rng = random.Random(a.seed + 1)
    pairs = [([(rng.randrange(n), 0.0)], [(rng.randrange(n), 1.0)]) for _ in range(a.pairs)]

    t0 = time.perf_counter()
    g = on.Graph(*cols, data_version=f"bench-{a.nx}x{a.ny}-s{a.seed}")
    t_graph = time.perf_counter() - t0
    t0 = time.perf_counter()
    exact = on.Router(g, edge_time, arc_cost, arc_real)
    t_router = time.perf_counter() - t0
    t0 = time.perf_counter()
    tiled = on.Router(g, edge_time, arc_cost, arc_real, tiles=tiles_of(cols[0], cols[1], cols[2], a.tiles))
    t_overlay = time.perf_counter() - t0

    def timed(fn):
        t = time.perf_counter()
        r = fn()
        return r, time.perf_counter() - t

    def singles(r):
        out = []
        for s, d in pairs:
            try:
                out.append(r.route(s, d))
            except on.NoRouteError:
                out.append(None)
        return out

    ex_single, t_ex_single = timed(lambda: singles(exact))
    ex_batch, t_ex_batch = timed(lambda: exact.route_many(pairs))
    ti_batch, t_ti_batch = timed(lambda: tiled.route_many(pairs))

    routed = 0
    for p, q, r in zip(ex_single, ex_batch, ti_batch):
        assert (p is None) == (q is None) == (r is None)
        if p is not None:
            routed += 1
            assert p.cost == q.cost and list(p.edges) == list(q.edges)
            assert abs(p.cost - r.cost) <= 1e-9 * max(1.0, abs(p.cost)), (p.cost, r.cost)

    print(f"python {platform.python_version()} on {platform.machine()} {platform.system()}, native {on.__version__} from {on.origin()[1]}")
    print(f"graph: {g.n_nodes:,} nodes, {g.n_edges:,} edges, {g.n_arcs:,} arcs; "
          f"overlay {a.tiles}x{a.tiles} tiles, {tiled.n_shortcuts:,} shortcuts")
    print(f"python-side generation {t_gen:.2f}s | Graph() {t_graph:.3f}s | Router() {t_router:.3f}s | "
          f"Router(tiles=...) {t_overlay:.3f}s")
    print(f"{a.pairs} pairs, {routed} routed")
    rows = [("exact, route() per pair", t_ex_single), ("exact, route_many()", t_ex_batch),
            ("overlay, route_many()", t_ti_batch)]

    try:
        import numpy as np
        from scipy.sparse import csr_matrix
        from scipy.sparse.csgraph import dijkstra
    except ImportError:
        print("scipy not installed: baseline and independent cross-check skipped")
    else:
        t0 = time.perf_counter()
        m = csr_matrix((np.maximum(np.array(arc_cost), 1e-6), (np.array(cols[5]), np.array(cols[6]))), shape=(n, n))
        srcs = np.array([s[0][0] for s, _ in pairs])
        dsts = np.array([d[0][0] for _, d in pairs])
        dist = np.array([dijkstra(m, indices=int(s), min_only=True)[int(t)] for s, t in zip(srcs, dsts)])
        t_scipy = time.perf_counter() - t0
        rows.append(("scipy dijkstra per pair (cost only)", t_scipy))
        checked = 0
        for (s, d), r, sd in zip(pairs, ex_batch, dist):
            e_s, e_t = s[0][0], d[0][0]
            if e_s == e_t:
                continue  # same edge, frac 0 -> 1: the direct arc, not a line-graph path
            want = edge_time[e_s] + sd
            if r is None:
                assert not math.isfinite(want)
            else:
                assert abs(r.cost - want) <= 1e-9 * max(1.0, want), (r.cost, want)
                checked += 1
        print(f"independent scipy cross-check: {checked} costs equal")
    for label, t in rows:
        print(f"  {label:<38} {t:8.3f}s  {a.pairs / t:10,.0f} pairs/s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
