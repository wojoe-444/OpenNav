"""Step 8 closing checks on a multi-state package (docs/multistate-results.md, "Step 8 final gate table").

    python -m benchmarks.step8 g4 PKG PAGES TRIPS.csv [TRIPS2.csv ...] --out g4.json
        G4 at scale: route every trip with the native sidecar router, then check every unpacked route against
        the package alone (never the sidecar), reading each tile once for all routes instead of once per route
        visit (`allowed.PathChecker` would re-read about 100 tiles per long trip). The batch check is the same
        rule as `PathChecker.violations`; `--cross-check N` runs `PathChecker` on N routes and on forged copies of
        them and requires the same verdicts.
    python -m benchmarks.step8 order-consistency PKG CLIP_GRAPH.pkl --out out.json
        Streaming snap-order of a package against a monolithic graph of a clip of the same parquet: every package
        edge whose key is in the clip graph must have snap ranks in the clip graph's edge order (the clip keeps
        the parquet's row order, so its edge order is the full monolith's order restricted to the clip).
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import random
import sys
import time
from pathlib import Path

import numpy as np


def _trips(paths):
    from benchmarks.multistate import read_trips
    out = []
    for p in paths:
        for t in read_trips(p):
            out.append(dict(t, set=Path(p).stem))
    return out


def route_all(store, pages, trips, cache_bytes, log):
    """Native routes as (tile, local, key) arrays; failures counted by kind, never dropped."""
    from opennav.tiles import SearchLimitError, SnapError
    from opennav.tiles.native import NativeTileRouter

    router = NativeTileRouter(store, cache_bytes=cache_bytes, pages=pages, path_check="off")
    routes, status = [], {}
    t0 = time.perf_counter()
    for i, trip in enumerate(trips):
        try:
            route = router.search(router.snap(*trip["o"]), router.snap(*trip["d"]), trip["when"])
            e = route.edges
            routes.append((np.asarray(e.tile, np.int64), np.asarray(e.local, np.int64), np.asarray(e.key, np.uint64)))
            status["ok"] = status.get("ok", 0) + 1
        except SnapError as exc:
            kind = "no_route" if "no route" in str(exc).lower() or type(exc).__name__ == "NoRouteError" else "snap_error"
            status[kind] = status.get(kind, 0) + 1
        except SearchLimitError:
            status["limit"] = status.get("limit", 0) + 1
        if log and (i + 1) % 1000 == 0:
            log(f"routed {i + 1}/{len(trips)} in {time.perf_counter() - t0:.0f}s")
    return routes, status, time.perf_counter() - t0


def batch_violations(store, routes, log=None):
    """`PathChecker.violations` for many routes at once, two passes over the tiles the routes touch.

    Pass 1 (each edge, in its own tile): the local index is in range, the stored key matches, the key is not an
    x-edge; record the edge's head (dst_tile, dst_slot). Pass 2 (each turn k-1 -> k, in the tile of edge k, which
    stores it): the previous edge's head is (this tile, a valid slot) and that slot's arcs contain edge k.
    Returns {route index: [reasons]} (empty for an allowed route) and counters."""
    from opennav.tiles.keys import NONE32

    n_routes = len(routes)
    tiles = np.concatenate([r[0] for r in routes]) if routes else np.zeros(0, np.int64)
    local = np.concatenate([r[1] for r in routes]) if routes else np.zeros(0, np.int64)
    keys = np.concatenate([r[2] for r in routes]) if routes else np.zeros(0, np.uint64)
    owner = np.repeat(np.arange(n_routes), [len(r[0]) for r in routes])
    first = np.zeros(len(tiles), bool)
    starts = np.cumsum([0] + [len(r[0]) for r in routes])[:-1]
    first[starts[[len(r[0]) > 0 for r in routes]]] = True
    head_t = np.full(len(tiles), -1, np.int64)
    head_s = np.full(len(tiles), NONE32, np.int64)
    bad = {}

    def flag(i, msg):
        bad.setdefault(int(owner[i]), []).append(msg)

    order = np.argsort(tiles, kind="stable")
    bounds = np.searchsorted(tiles[order], np.arange(store.n_tiles + 1))
    t0 = time.perf_counter()
    for t in range(store.n_tiles):                       # pass 1: edges
        idx = order[bounds[t]:bounds[t + 1]]
        if not len(idx):
            continue
        tile = store.load(t)
        n = tile.n_edges
        loc = local[idx]
        inside = (loc >= 0) & (loc < n)
        for i in idx[~inside]:
            flag(i, f"edge local {int(local[i])} outside tile {t}")
        ok = idx[inside]
        lk = local[ok]
        stored = tile.c["edge_key"][lk].astype(np.uint64)
        for i in ok[stored != keys[ok]]:
            flag(i, f"key {int(keys[i]):#x} not stored at {t}/{int(local[i])}")
        xk = np.asarray(tile.c["x_edge_key"], dtype=np.uint64)
        if len(xk):
            for i in ok[np.isin(keys[ok], xk)]:
                flag(i, f"key {int(keys[i]):#x} is an x-edge of tile {t}")
        head_t[ok] = tile.c["dst_tile"][lk]
        head_s[ok] = tile.c["dst_slot"][lk]
    if log:
        log(f"pass 1 (edges): {time.perf_counter() - t0:.0f}s")
    turn = ~first                                         # edge k with a predecessor in the same route
    prev = np.flatnonzero(turn) - 1
    cur = np.flatnonzero(turn)
    wrong_tile = (head_s[prev] == NONE32) | (head_t[prev] != tiles[cur])
    for p, c in zip(prev[wrong_tile], cur[wrong_tile]):
        flag(c, f"no stored turn {int(keys[p]):#x} -> {int(keys[c]):#x}")
    prev, cur = prev[~wrong_tile], cur[~wrong_tile]
    torder = np.argsort(tiles[cur], kind="stable")
    prev, cur = prev[torder], cur[torder]
    tb = np.searchsorted(tiles[cur], np.arange(store.n_tiles + 1))
    t1 = time.perf_counter()
    for t in range(store.n_tiles):                       # pass 2: turns, in the tile of the edge turned onto
        a, b = tb[t], tb[t + 1]
        if a == b:
            continue
        tile = store.load(t)
        arc_out = tile.c["arc_out"]
        for p, c in zip(prev[a:b], cur[a:b]):
            lo, hi = tile.arcs(int(head_s[p]))
            if int(local[c]) not in set(arc_out[lo:hi].tolist()):
                flag(c, f"{int(keys[p]):#x} -> {int(keys[c]):#x} is not an allowed turn")
    if log:
        log(f"pass 2 (turns): {time.perf_counter() - t1:.0f}s")
    return bad, dict(routes=n_routes, edges=int(len(tiles)), transitions=int(turn.sum()),
                     tiles_read_pass1=int((np.diff(bounds) > 0).sum()), tiles_read_pass2=int((np.diff(tb) > 0).sum()))


def _forge(route, rng, store):
    """Two forged copies of a route: a middle edge dropped (a turn that is not stored, unless the dropped edge
    was a U-turn-free no-op) and an edge key replaced by another stored edge's key of the same tile."""
    t, l, k = route
    out = []
    if len(t) >= 3:
        j = rng.randrange(1, len(t) - 1)
        out.append(("drop", (np.delete(t, j), np.delete(l, j), np.delete(k, j))))
    j = rng.randrange(len(t))
    keys = store.load(int(t[j])).c["edge_key"]
    other = int(l[j]) + 1 if int(l[j]) + 1 < len(keys) else int(l[j]) - 1
    if other >= 0:
        k2 = k.copy()
        k2[j] = np.uint64(int(keys[other]))
        out.append(("key", (t, l, k2)))
    return out


def g4(args):
    from opennav.tiles import TileStore
    from opennav.tiles.allowed import PathChecker
    from opennav.tiles.router import EdgeList

    log = (lambda m: print(f"[{time.strftime('%H:%M:%S')}] {m}", file=sys.stderr, flush=True))
    store = TileStore(args.pkg)
    trips = _trips(args.trips)
    routes, status, route_s = route_all(store, args.pages, trips, args.cache_bytes, log)
    log(f"routed {len(trips)} trips: {status} in {route_s:.0f}s")
    t0 = time.perf_counter()
    bad, counts = batch_violations(store, routes, log)
    check_s = time.perf_counter() - t0
    rep = dict(trips=len(trips), trip_sets={s: sum(t["set"] == s for t in trips) for s in {t["set"] for t in trips}},
               status=status, route_s=route_s, check_s=check_s, routes_with_violations=len(bad),
               examples={str(k): v[:3] for k, v in list(bad.items())[:10]}, **counts)
    if args.cross_check:
        rng = random.Random(args.seed)
        sample = rng.sample(range(len(routes)), min(args.cross_check, len(routes)))
        checker = PathChecker(store, cache_bytes=args.checker_cache)
        forged, kinds = [], []
        for i in sample:
            for kind, f in _forge(routes[i], rng, store):
                forged.append(f)
                kinds.append(kind)
        items = [routes[i] for i in sample] + forged
        t1 = time.perf_counter()
        ref = [bool(checker.violations(EdgeList(*r))) for r in items]
        ref_s = time.perf_counter() - t1
        got, _ = batch_violations(store, items)
        mine = [i in got for i in range(len(items))]
        rep["cross_check"] = dict(
            real_routes=len(sample), forged=len(forged), forged_kinds={k: kinds.count(k) for k in set(kinds)},
            same_verdict=sum(a == b for a, b in zip(ref, mine)), items=len(items),
            pathchecker_flags_real=sum(ref[:len(sample)]), pathchecker_flags_forged=sum(ref[len(sample):]),
            batch_flags_real=sum(mine[:len(sample)]), batch_flags_forged=sum(mine[len(sample):]),
            pathchecker_s=ref_s)
    Path(args.out).write_text(json.dumps(rep, indent=1))
    return rep


def order_consistency(args):
    """Every package edge found in the clip graph: its snap-order rank, sorted by the clip graph's edge index, must
    be strictly increasing (same relative order); and edges of the clip graph missing from the package counted."""
    from opennav.engine.graph import RoadGraph
    from opennav.tiles import TileStore
    from opennav.tiles.keys import edge_key
    from opennav.tiles.snap import SnapOrder

    store = TileStore(args.pkg)
    g = RoadGraph.load(args.graph)
    seg_ids = g.seg_ids
    gkeys = np.array([edge_key(seg_ids[g.seg_idx[e]], int(g.piece_idx[e]), bool(g.forward[e]))
                      for e in range(g.n_edges)], dtype=np.uint64)
    korder = np.argsort(gkeys, kind="stable")
    sorted_keys = gkeys[korder]
    # only tiles whose node extent meets the clip graph's (plus a margin): a clip edge in a skipped tile would
    # show up as missing_from_package, so the shortcut cannot hide one
    pad = args.margin_deg
    lat0, lat1 = float(g.node_lat.min()) - pad, float(g.node_lat.max()) + pad
    lon0, lon1 = float(g.node_lon.min()) - pad, float(g.node_lon.max()) + pad
    tiles = [t for t, m in enumerate(store.manifest["tiles"])
             if m["extent"][0] <= lat1 and m["extent"][1] >= lat0 and m["extent"][2] <= lon1 and m["extent"][3] >= lon0]
    order = SnapOrder(store, max_bytes=64_000_000)
    found_rank, found_clip = [], []
    for t in tiles:
        ek = np.asarray(store.load(t).c["edge_key"], dtype=np.uint64)
        pos = np.minimum(np.searchsorted(sorted_keys, ek), len(sorted_keys) - 1)
        hit = np.flatnonzero(sorted_keys[pos] == ek)
        if not len(hit):
            continue
        found_rank.extend(np.asarray(order.ranks(t), dtype=np.int64)[hit].tolist())
        found_clip.extend(korder[pos[hit]].tolist())
    found_rank, found_clip = np.array(found_rank), np.array(found_clip)
    by_clip = found_rank[np.argsort(found_clip)]
    inversions = int((np.diff(by_clip) <= 0).sum())
    rep = dict(clip_edges=int(g.n_edges), tiles_read=len(tiles), found_in_package=int(len(found_rank)),
               missing_from_package=int(g.n_edges - len(set(found_clip.tolist()))),
               rank_inversions=inversions, ranks_unique=bool(len(np.unique(found_rank)) == len(found_rank)),
               rank_min=int(found_rank.min()) if len(found_rank) else None,
               rank_max=int(found_rank.max()) if len(found_rank) else None)
    Path(args.out).write_text(json.dumps(rep, indent=1))
    return rep


def main(argv=None):
    for name in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ.setdefault(name, "1")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="phase", required=True)
    p = sub.add_parser("g4")
    p.add_argument("pkg"); p.add_argument("pages"); p.add_argument("trips", nargs="+")
    p.add_argument("--out", required=True)
    p.add_argument("--cache-bytes", type=int, default=300_000_000)
    p.add_argument("--cross-check", type=int, default=0)
    p.add_argument("--checker-cache", type=int, default=300_000_000)
    p.add_argument("--seed", type=int, default=8)
    p = sub.add_parser("order-consistency")
    p.add_argument("pkg"); p.add_argument("graph"); p.add_argument("--out", required=True)
    p.add_argument("--margin-deg", type=float, default=0.05, help="tiles read: extent within this of the clip")
    a = ap.parse_args(argv)
    res = {"g4": g4, "order-consistency": order_consistency}[a.phase](a)
    print(json.dumps(res, indent=1, default=str))


if __name__ == "__main__":
    main()
