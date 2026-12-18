"""Atlanta tile parity tests and gates (docs/national-tiles.md sections 11-12): P1-P6, P8, G2-G5.

Offline: uses the local Atlanta `graph.pkl` / `segments.parquet` and packages built by
`benchmarks.native_tiles_atlanta build` (one directory per cut: ROOT/t16, ROOT/t64, ROOT/t256, each with a
prepared sidecar ROOT/tN-pages). Every phase runs in its own process and writes JSON under ROOT/gates/.

    python -m benchmarks.tile_gates corpus ROOT            # P2/G4 trips, P3 turn cases, P4 points
    python -m benchmarks.tile_gates oracle ROOT --shard 0/2  # monolithic Router (resumable shards)
    python -m benchmarks.tile_gates native ROOT --tiles 64   # tiled routes + allowed-edge checks + snaps
    python -m benchmarks.tile_gates matched ROOT            # oracle on tile snaps where snaps differed
    python -m benchmarks.tile_gates p1 ROOT --tiles 64
    python -m benchmarks.tile_gates p6 ROOT                 # 1 vs 2 workers, cache sizes, order (G5)
    python -m benchmarks.tile_gates p8 ROOT                 # national@1: a second synthetic metro, same package
    python -m benchmarks.tile_gates g2c ROOT                # G2 after graph build 2: both builders, P1, shift
    python -m benchmarks.tile_gates p7t ROOT --profile hgv@1  # P7 on tiles (car@1 / hgv@1), then p7report
    python -m benchmarks.tile_gates r5ms ROOT --pairs 2000   # multi-state snaps vs the metro oracles (R5)
    python -m benchmarks.tile_gates g2 ROOT                 # rebuild from shuffled parquet, byte-identical
    python -m benchmarks.tile_gates report ROOT

Nothing is dropped from a denominator: no-road endpoints, unreachable pairs, snap differences, equal-cost
alternatives and checks that were not run are all counted and reported.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import sys
from datetime import datetime, timedelta
from pathlib import Path
from time import perf_counter, process_time

COST_TOL = 1e-3      # P2: routing cost, and ETA for equal-cost alternatives (seconds)
REL_TOL = 1e-9       # P5 (f64 test build): ETA and distance, relative
FRAC_TOL = 1e-6      # P4: snap fractions
CUTS = (16, 64, 256)
STRATA = ("0", "1", "2", "3+")


# --------------------------------------------------------------------------- shared helpers (also used by tests)
def path_hash(keys) -> str:
    return hashlib.sha256(b"".join(int(k).to_bytes(8, "little") for k in keys)).hexdigest()


def crossings(edges) -> int:
    """Number of tile changes along a path of `EdgeRef`s (0 = the route stays in one tile)."""
    return sum(a.tile != b.tile for a, b in zip(edges, edges[1:]))


def stratum(n: int) -> str:
    return str(n) if n < 3 else "3+"


def offset_point(lat, lon, d_m, theta):
    return (lat + d_m * math.sin(theta) / 110540.0,
            lon + d_m * math.cos(theta) / (111320.0 * math.cos(math.radians(lat))))


def near_cut(store, lat, lon, d_m) -> bool:
    """True only if some point within `d_m` (8 directions, at d and d/2) lies in another tile, i.e. a
    tile boundary is provably within `d_m`. Points it rejects may still be near a cut (thin slivers)."""
    home = store.tile_of_point(lat, lon)
    for k in range(8):
        for d in (d_m, d_m / 2):
            if store.tile_of_point(*offset_point(lat, lon, d, k * math.pi / 4)) != home:
                return True
    return False


def departure_for(rng, index):
    """Alternate free flow and traffic; traffic minutes cover a weekday and a Saturday."""
    if index % 2 == 0:
        return None, False
    day = datetime.fromisoformat("2026-11-18T00:00:00-05:00" if rng.random() < 0.8 else "2026-11-21T00:00:00-05:00")
    return (day + timedelta(minutes=rng.randrange(5 * 60, 22 * 60))).isoformat(), True


def snap_sig(snap, key_of=None):
    """[[edge_key, fraction], ...] sorted by key; `key_of` maps oracle edge ids to keys."""
    pairs = [[int(key_of(e) if key_of else e.key), float(f)] for e, f in snap.edges]
    return sorted(pairs)


def same_snap(a, b, tol=FRAC_TOL) -> bool:
    return [k for k, _ in a] == [k for k, _ in b] and all(abs(x - y) <= tol for (_, x), (_, y) in zip(a, b))


def classify(tile, oracle):
    """P2/P3 verdict for one pair. Both sides: {status, path, cost, distance_m, duration_s}."""
    if tile["status"] != oracle["status"]:
        return "outcome-mismatch"
    if tile["status"] != "ok":
        return "same-failure"
    dcost = abs(tile["cost"] - oracle["cost"])
    if tile["path"] == oracle["path"]:
        if dcost <= COST_TOL and _rel(tile["duration_s"], oracle["duration_s"]) <= REL_TOL \
                and _rel(tile["distance_m"], oracle["distance_m"]) <= REL_TOL:
            return "match"
        return "metric-mismatch"
    if dcost <= COST_TOL and abs(tile["duration_s"] - oracle["duration_s"]) <= COST_TOL:
        return "equal-cost-alternative"  # listed, not asserted: the second-best gap is <= 1e-3 s here
    return "path-mismatch"


def _rel(a, b):
    return abs(a - b) / max(abs(a), abs(b), 1e-12)


def mono_index(graph):
    """Sorted edge keys and sorted (edge_key, edge_key) turn arcs of the monolithic car graph."""
    import numpy as np
    from opennav.engine.search import Router
    from opennav.tiles import edge_key
    keys = np.array([edge_key(graph.seg_ids[graph.seg_idx[e]], int(graph.piece_idx[e]), bool(graph.forward[e]))
                     for e in range(graph.n_edges)], dtype=np.uint64)
    router = Router.__new__(Router)
    router.g = graph
    from opennav.engine.profile import CostModel, Params
    router.model = CostModel(graph, Params.load())
    router._build_turns()
    arcs = np.stack([keys[router.t_in], keys[router.t_out]], axis=1)
    arcs = arcs[np.lexsort((arcs[:, 1], arcs[:, 0]))]
    return np.sort(keys), arcs, keys


class MonoChecker:
    """Independent G4 check against the monolithic car graph: every edge and every turn must exist there."""

    def __init__(self, edge_keys, arcs):
        self.edge_keys, self.arcs = edge_keys, arcs

    def violations(self, keys) -> int:
        import numpy as np
        k = np.asarray(keys, dtype=np.uint64)
        bad = 0
        pos = np.searchsorted(self.edge_keys, k)
        bad += int(((pos >= len(self.edge_keys)) | (self.edge_keys[np.minimum(pos, len(self.edge_keys) - 1)] != k)).sum())
        for a, b in zip(k[:-1], k[1:]):
            lo = np.searchsorted(self.arcs[:, 0], a, side="left")
            hi = np.searchsorted(self.arcs[:, 0], a, side="right")
            if b not in self.arcs[lo:hi, 1]:
                bad += 1
        return bad


def tile_result(router, src, dst, departure, traffic):
    from opennav.tiles import SnapError
    when = None if departure is None else datetime.fromisoformat(departure)
    try:
        route = router.search(src, dst, when, traffic)
    except SnapError:
        return dict(status="unreachable"), None
    keys = [int(e.key) for e in route.edges]
    return dict(status="ok", path=path_hash(keys), n=len(keys), cost=route.cost, distance_m=route.distance_m,
                duration_s=route.duration_s, crossings=crossings(route.edges), tiles=route.tiles_touched), route


def oracle_result(router, src, dst, departure, traffic):
    from opennav.engine.search import traversed_fractions
    from opennav.tiles import edge_key
    g = router.g
    when = None if departure is None else datetime.fromisoformat(departure)
    try:
        (path,) = router.search(src, dst, when, traffic=traffic, alternatives=0)
    except ValueError:
        return dict(status="unreachable")
    times, turns = router.path_times(path)
    frac = traversed_fractions(len(path.edges), path.start_frac, path.end_frac)
    keys = [edge_key(g.seg_ids[g.seg_idx[e]], int(g.piece_idx[e]), bool(g.forward[e])) for e in path.edges]
    return dict(status="ok", path=path_hash(keys), n=len(keys), cost=float(path.cost),
                distance_m=float((g.length_m[path.edges] * frac).sum()), duration_s=float((times + turns).sum()))


# --------------------------------------------------------------------------- phases
def _gates(root):
    d = Path(root) / "gates"
    d.mkdir(exist_ok=True)
    return d


GRAPH_PATH = None   # --graph: the oracle graph (default: the region's graph.pkl)


def _graph():
    from opennav.engine.graph import RoadGraph
    from opennav.engine.native import region_dir
    return RoadGraph.load(GRAPH_PATH or region_dir("atlanta") / "graph.pkl")


def _native(root, cut, cache_bytes=64_000_000):
    from opennav.tiles import TileStore
    from opennav.tiles.native import NativeTileRouter
    store = TileStore(Path(root) / f"t{cut}")
    return NativeTileRouter(store, cache_bytes=cache_bytes, pages=Path(root) / f"t{cut}-pages")


def _points(rng, graph, bbox, n):
    west, south, east, north = bbox
    out = []
    while len(out) < n:
        node = rng.randrange(graph.n_nodes)
        lat = float(graph.node_lat[node]) + rng.uniform(-0.0002, 0.0002)
        lon = float(graph.node_lon[node]) + rng.uniform(-0.0002, 0.0002)
        if south <= lat <= north and west <= lon <= east:
            out.append((round(lat, 8), round(lon, 8)))
    return out


def corpus(args):
    """P2: 1,000 pairs per stratum of cut crossings on the 64-tile cut + 1,000 pairs with an endpoint within 50 m
    of a cut; G4: 5,000 more random pairs; P3: every ban and every ghost restricted entry crossing a cut (all
    cuts); P4: 18,000 random points + 2,000 within 10 m of a cut, per cut."""
    import numpy as np
    from opennav.data.regions import REGIONS
    from opennav.engine.graph import F_RESTRICTED
    from opennav.tiles import SnapError, TileStore, morton
    rng = random.Random(args.seed)
    graph = _graph()
    bbox = REGIONS["atlanta"]
    out = _gates(args.root)
    t0 = perf_counter()
    sorted_keys, arcs, keys = mono_index(graph)
    np.save(out / "mono_edge_keys.npy", sorted_keys)
    np.save(out / "mono_arcs.npy", arcs)
    router = _native(args.root, 64)
    gen = dict(candidates=0, no_road=0, unreachable=0, stratum_full=0)
    buckets = {s: [] for s in STRATA}
    n_per = args.per_stratum

    def try_pair(origin, destination, index):
        departure, traffic = departure_for(rng, index)
        gen["candidates"] += 1
        try:
            src, dst = router.snap(*origin), router.snap(*destination)
        except SnapError:
            gen["no_road"] += 1
            return None
        res, _ = tile_result(router, src, dst, departure, traffic)
        if res["status"] != "ok":
            gen["unreachable"] += 1
            return None
        return dict(o=origin, d=destination, departure=departure, traffic=traffic, crossings64=res["crossings"])

    while any(len(b) < n_per for b in buckets.values()):
        (origin,) = _points(rng, graph, bbox, 1)
        # log-uniform trip length; once the shortest or longest stratum is full, stop sampling lengths that
        # mostly land there (a sampling aid only: every kept pair's stratum is its measured crossing count)
        lo = 150 if len(buckets["0"]) < n_per else 800
        hi = 40_000 if len(buckets["3+"]) < n_per else 9_000
        dist = math.exp(rng.uniform(math.log(lo), math.log(hi)))
        if gen["candidates"] % 500 == 0 and gen["candidates"] != gen.get("_shown"):
            gen["_shown"] = gen["candidates"]
            print("corpus:", gen, {k: len(v) for k, v in buckets.items()}, file=sys.stderr, flush=True)
        destination = offset_point(*origin, dist, rng.uniform(0, 2 * math.pi))
        if not (bbox[1] <= destination[0] <= bbox[3] and bbox[0] <= destination[1] <= bbox[2]):
            continue
        trip = try_pair(origin, destination, gen["candidates"])
        if trip is None:
            continue
        b = buckets[stratum(trip["crossings64"])]
        if len(b) < n_per:
            b.append(trip)
        else:
            gen["stratum_full"] += 1
    store64 = TileStore(Path(args.root) / "t64")
    near = []
    near_tries = 0
    while len(near) < args.near_cut:
        (origin,) = _points(rng, graph, bbox, 1)
        near_tries += 1
        if not near_cut(store64, *origin, 50.0):
            continue
        dist = math.exp(rng.uniform(math.log(150), math.log(40_000)))
        destination = offset_point(*origin, dist, rng.uniform(0, 2 * math.pi))
        if rng.random() < 0.5:
            origin, destination = destination, origin
        trip = try_pair(origin, destination, gen["candidates"])
        if trip is not None:
            near.append(trip)
    p2 = [dict(t, set=f"stratum-{s}") for s in STRATA for t in buckets[s]] + [dict(t, set="near-cut-50m") for t in near]
    g4 = []
    pts = _points(rng, graph, bbox, 2 * args.g4_extra)
    for i in range(args.g4_extra):
        departure, traffic = departure_for(rng, i)
        g4.append(dict(o=pts[2 * i], d=pts[2 * i + 1], departure=departure, traffic=traffic, set="g4-random"))
    # P3: turn cases whose two edges are owned by different tiles, per cut
    p3 = {}
    ncode = morton(graph.node_lat, graph.node_lon)
    t_in, t_out = _turns(graph)
    restricted = (graph.flags & F_RESTRICTED) > 0
    for cut in CUTS:
        st = TileStore(Path(args.root) / f"t{cut}")
        tile_of_node = np.searchsorted(st.boundaries, ncode, side="right")
        own = tile_of_node[graph.src]
        bans = sorted((int(f), int(t)) for f, t in graph.banned if own[f] != own[t])
        cross = own[t_in] != own[t_out]
        entry = cross & restricted[t_out] & ~restricted[t_in]
        p3[str(cut)] = dict(bans=[[int(keys[f]), int(keys[t])] for f, t in bans],
                            restricted_entries=[[int(keys[f]), int(keys[t])] for f, t in zip(t_in[entry], t_out[entry])],
                            all_bans=len(graph.banned), cross_arcs=int(cross.sum()))
    p3_cases = sorted({tuple(c) for cut in p3.values() for kind in ("bans", "restricted_entries") for c in cut[kind]})
    p3_items = []
    for i, (fk, tk) in enumerate(p3_cases):
        departure, traffic = departure_for(rng, i)
        p3_items.append(dict(fe=fk, te=tk, departure=departure, traffic=traffic))
    # P4 points
    p4_random = _points(rng, graph, bbox, args.p4_random)
    p4_near = {}
    for cut in CUTS:
        st = TileStore(Path(args.root) / f"t{cut}")
        pts, tries = [], 0
        while len(pts) < args.p4_near:
            (p,) = _points(rng, graph, bbox, 1)
            tries += 1
            if near_cut(st, *p, 10.0):
                pts.append(p)
        p4_near[str(cut)] = dict(points=pts, tries=tries)
    gen.pop("_shown", None)
    doc = dict(seed=args.seed, generation=gen, near_cut_tries=near_tries, p2=p2, g4=g4, p3=p3, p3_items=p3_items,
               p4_random=p4_random, p4_near=p4_near, seconds=perf_counter() - t0)
    (out / "corpus.json").write_text(json.dumps(doc))
    return dict(p2=len(p2), g4=len(g4), p3_items=len(p3_items), generation=gen, near_cut_tries=near_tries,
                p3_counts={c: dict(bans=len(v["bans"]), restricted_entries=len(v["restricted_entries"]),
                                   cross_arcs=v["cross_arcs"]) for c, v in p3.items()},
                seconds=perf_counter() - t0)


def _turns(graph):
    from opennav.engine.profile import CostModel, Params
    from opennav.engine.search import Router
    r = Router.__new__(Router)
    r.g, r.model = graph, CostModel(graph, Params.load())
    r._build_turns()
    return r.t_in, r.t_out


def _items(doc):
    """Every routed item, with a stable id: P2 pairs, G4 pairs, P3 turn cases."""
    return ([("p2", i, t) for i, t in enumerate(doc["p2"])] + [("g4", i, t) for i, t in enumerate(doc["g4"])]
            + [("p3", i, t) for i, t in enumerate(doc["p3_items"])])


def oracle(args):
    """Monolithic `Router` on the P2 pairs and P3 turn cases (G4 extras need no oracle), plus P4 snaps."""
    import numpy as np
    from opennav.engine.search import Router, Snap
    from opennav.tiles import edge_key
    out = _gates(args.root)
    doc = json.loads((out / "corpus.json").read_text())
    shard, n_shards = (int(x) for x in args.shard.split("/"))
    path = out / f"oracle-{shard}of{n_shards}.jsonl"
    done = set()
    if path.exists():
        done = {json.loads(line)["id"] for line in path.read_text().splitlines() if line.strip()}
    t0 = perf_counter()
    graph = _graph()
    router = Router(graph)
    keys = np.array([edge_key(graph.seg_ids[graph.seg_idx[e]], int(graph.piece_idx[e]), bool(graph.forward[e]))
                     for e in range(graph.n_edges)], dtype=np.uint64)
    index = {int(k): e for e, k in enumerate(keys)}
    key_of = lambda e: int(keys[e])  # noqa: E731
    load_s = perf_counter() - t0
    routes = [(kind, i, t) for kind, i, t in _items(doc) if kind in ("p2", "p3")]
    todo = [x for j, x in enumerate(routes) if j % n_shards == shard]
    if shard == 0:  # P4 snaps are cheap: one shard does them all
        todo += [("p4", i, p) for i, p in enumerate(doc["p4_random"])]
        todo += [(f"p4n{cut}", i, p) for cut in CUTS for i, p in enumerate(doc["p4_near"][str(cut)]["points"])]
    t1, n = perf_counter(), 0
    with path.open("a") as stream:
        for kind, i, item in todo:
            rid = f"{kind}:{i}"
            if rid in done:
                continue
            rec = dict(id=rid)
            if kind.startswith("p4"):
                try:
                    s = router.snap(*item)
                    rec.update(status="ok", snap=snap_sig(s, key_of), dist_m=s.dist_m)
                except ValueError:
                    rec.update(status="no-road")
            elif kind == "p3":
                fe, te = index[item["fe"]], index[item["te"]]
                src = Snap(0.0, 0.0, 0.0, [(fe, 0.5)])
                dst = Snap(0.0, 0.0, 0.0, [(te, 0.5)])
                rec.update(oracle_result(router, src, dst, item["departure"], item["traffic"]))
            else:
                try:
                    src, dst = router.snap(*item["o"]), router.snap(*item["d"])
                except ValueError:
                    rec.update(status="no-road")
                else:
                    rec.update(oracle_result(router, src, dst, item["departure"], item["traffic"]),
                               snaps=[snap_sig(src, key_of), snap_sig(dst, key_of)])
            stream.write(json.dumps(rec) + "\n")
            stream.flush()
            n += 1
    return dict(shard=args.shard, new=n, load_s=load_s, seconds=perf_counter() - t1)


def native(args):
    """Tiled routes for every item on one cut, with both allowed-edge checks (package and monolith)."""
    import numpy as np
    import psutil
    from opennav.tiles import SnapError, TileStore
    from opennav.tiles.allowed import PathChecker
    from opennav.tiles.router import EdgeRef, TileSnap
    out = _gates(args.root)
    doc = json.loads((out / "corpus.json").read_text())
    cut = args.tiles
    t0 = perf_counter()
    router = _native(args.root, cut, args.cache_bytes)
    store = router.store
    checker = PathChecker(TileStore(store.root), cache_bytes=400_000_000)
    mono = MonoChecker(np.load(out / "mono_edge_keys.npy"), np.load(out / "mono_arcs.npy"))
    where = {}
    for t in range(store.n_tiles):
        for local, k in enumerate(store.load(t).c["edge_key"].tolist()):
            where[k] = (t, local)
    load_s = perf_counter() - t0
    results = {}
    viol = dict(routes=0, package=0, monolith=0, examples=[])
    t1, cpu1 = perf_counter(), process_time()
    route_s = 0.0
    for kind, i, item in _items(doc):
        rid = f"{kind}:{i}"
        b = perf_counter()
        if kind == "p3":
            fe, te = where[item["fe"]], where[item["te"]]
            src = TileSnap(0.0, 0.0, 0.0, [(EdgeRef(*fe, item["fe"]), 0.5)])
            dst = TileSnap(0.0, 0.0, 0.0, [(EdgeRef(*te, item["te"]), 0.5)])
            snaps = None
        else:
            try:
                src, dst = router.snap(*item["o"]), router.snap(*item["d"])
            except SnapError:
                results[rid] = dict(status="no-road")
                continue
            snaps = [snap_sig(src), snap_sig(dst)]
        res, route = tile_result(router, src, dst, item["departure"], item["traffic"])
        route_s += perf_counter() - b
        if snaps is not None:
            res.update(snaps=snaps, tie=bool(src.tie or dst.tie))
        if route is not None:
            viol["routes"] += 1
            pv = checker.violations(route.edges)
            mv = mono.violations([e.key for e in route.edges])
            viol["package"] += bool(pv)
            viol["monolith"] += bool(mv)
            if (pv or mv) and len(viol["examples"]) < 20:
                viol["examples"].append(dict(id=rid, package=pv[:3], monolith=mv))
        results[rid] = res
    wall, cpu = perf_counter() - t1, process_time() - cpu1
    snaps = {}
    for kind, pts in [("p4", doc["p4_random"]), (f"p4n{cut}", doc["p4_near"][str(cut)]["points"])]:
        for i, p in enumerate(pts):
            try:
                s = router.snap(*p)
                snaps[f"{kind}:{i}"] = dict(status="ok", snap=snap_sig(s), tie=bool(s.tie), dist_m=s.dist_m)
            except SnapError:
                snaps[f"{kind}:{i}"] = dict(status="no-road")
    proc = psutil.Process()
    rep = dict(cut=cut, tiles=store.n_tiles, load_s=load_s, wall_s=wall, cpu_s=cpu, route_s=route_s,
               items=len(results), allowed=viol, peak_rss=getattr(proc.memory_info(), "peak_wset", None),
               cache_bytes=args.cache_bytes)
    (out / f"native-t{cut}.json").write_text(json.dumps(dict(report=rep, results=results, snaps=snaps)))
    return rep


def _oracle_records(out):
    recs = {}
    for p in sorted(out.glob("oracle-*of*.jsonl")):
        for line in p.read_text().splitlines():
            if line.strip():
                r = json.loads(line)
                recs[r["id"]] = r
    return recs


def matched(args):
    """Oracle routes on the *tile* snaps for P2 pairs whose snaps differ from the oracle's (any cut)."""
    from opennav.engine.search import Router, Snap
    from opennav.tiles import edge_key
    out = _gates(args.root)
    doc = json.loads((out / "corpus.json").read_text())
    orc = _oracle_records(out)
    need = {}
    for cut in CUTS:
        p = out / f"native-t{cut}.json"
        if not p.exists():
            continue
        for rid, r in json.loads(p.read_text())["results"].items():
            o = orc.get(rid)
            if rid.startswith("p2") and r.get("snaps") and o and o.get("snaps") and not all(
                    same_snap(a, b) for a, b in zip(r["snaps"], o["snaps"])):
                need[(rid, json.dumps(r["snaps"]))] = r["snaps"]
    path = out / "matched.json"
    have = json.loads(path.read_text()) if path.exists() else {}
    todo = {k: v for k, v in need.items() if f"{k[0]}|{k[1]}" not in have}
    if todo:
        graph = _graph()
        router = Router(graph)
        keys = [edge_key(graph.seg_ids[graph.seg_idx[e]], int(graph.piece_idx[e]), bool(graph.forward[e]))
                for e in range(graph.n_edges)]
        index = {int(k): e for e, k in enumerate(keys)}
        for (rid, sig), snaps in todo.items():
            item = doc["p2"][int(rid.split(":")[1])]
            src, dst = (Snap(0.0, 0.0, 0.0, [(index[k], f) for k, f in s]) for s in snaps)
            have[f"{rid}|{sig}"] = oracle_result(router, src, dst, item["departure"], item["traffic"])
        path.write_text(json.dumps(have))
    return dict(needed=len(need), computed=len(todo))


def p1(args):
    from opennav.tiles import TileStore, check_build_parity, parity_ok
    t0 = perf_counter()
    graph = _graph()
    store = TileStore(Path(args.root) / f"t{args.tiles}", verify="full")
    rep = check_build_parity(store, graph)
    rep.update(cut=args.tiles, tiles=store.n_tiles, ok=parity_ok(rep), seconds=perf_counter() - t0)
    (_gates(args.root) / f"p1-t{args.tiles}.json").write_text(json.dumps(rep))
    return rep


def p6(args):
    """G5: identical bits for 1 vs 2 workers (processes and threads), raw cache 0 vs large, od vs tile vs input vs
    random order (64 tiles)."""
    from opennav.tiles.batch import digest, route_trips
    out = _gates(args.root)
    doc = json.loads((out / "corpus.json").read_text())
    trips = [(tuple(t["o"]), tuple(t["d"]), t["departure"], t["traffic"]) for t in doc["p2"] + doc["g4"]]
    if args.limit:
        trips = trips[:args.limit]
    root, pages = Path(args.root) / "t64", Path(args.root) / "t64-pages"
    configs = [("1 worker, 64 MB, od order", dict(workers=1, cache_bytes=64_000_000)),
               ("2 workers, 64 MB, od order", dict(workers=2, cache_bytes=64_000_000)),
               ("2 workers, 64 MB, tile order", dict(workers=2, cache_bytes=64_000_000, order="tile")),
               ("1 worker, 0 B cache", dict(workers=1, cache_bytes=0)),
               ("1 worker, 2 GB cache (unbounded)", dict(workers=1, cache_bytes=2_000_000_000)),
               ("1 worker, 64 MB, random order", dict(workers=1, cache_bytes=64_000_000, order="random", seed=5)),
               ("2 workers, 64 MB, input order, chunk 97", dict(workers=2, cache_bytes=64_000_000, order="input",
                                                                 chunk=97)),
               ("2 threads, 2 x 64 MB shared, od order", dict(workers=2, cache_bytes=64_000_000,
                                                              worker_mode="threads")),
               ("2 threads, 2 x 2 MB shared (evicting), input order, chunk 7",
                dict(workers=2, cache_bytes=2_000_000, worker_mode="threads", order="input", chunk=7))]
    runs = []
    base = None
    for name, kw in configs:
        t0 = perf_counter()
        res = route_trips(root, trips, pages=pages, **kw)
        d = digest(res)
        base = base or res
        diff = sum(a != b for a, b in zip(base, res))
        runs.append(dict(config=name, digest=d, seconds=perf_counter() - t0, trips=len(res), differing_trips=diff,
                         statuses={s: sum(r["status"] == s for r in res) for s in ("ok", "no-road", "unreachable")}))
    rep = dict(trips=len(trips), runs=runs, bitwise_equal=len({r["digest"] for r in runs}) == 1)
    (out / "p6.json").write_text(json.dumps(rep))
    return rep


def synthetic_metro(lat0=33.75, lon0=-82.30, n=50, step_m=100.0):
    """A dense grid of primary roads (denser than any Atlanta cell), as Overture-shaped rows."""
    import struct

    def wkb(coords):
        return struct.pack("<BII", 1, 2, len(coords)) + b"".join(struct.pack("<dd", x, y) for x, y in coords)

    dlat = step_m / 110540.0
    dlon = step_m / (111320.0 * math.cos(math.radians(lat0)))
    pt = lambda i, j: (lon0 + i * dlon, lat0 + j * dlat)  # noqa: E731
    rows = []
    for j in range(n):
        for i in range(n):
            for di, dj, tag in ((1, 0, "h"), (0, 1, "v")):
                if i + di >= n or j + dj >= n:
                    continue
                a, b = f"syn-n{i}_{j}", f"syn-n{i + di}_{j + dj}"
                rows.append({"id": f"syn-{tag}{i}_{j}", "names": {"primary": f"Syn {tag}{j if tag == 'h' else i}"},
                             "class": "primary" if (i + j) % 2 == 0 else "secondary", "subclass": None,
                             "connectors": [{"connector_id": a, "at": 0.0}, {"connector_id": b, "at": 1.0}],
                             "road_flags": None, "access_restrictions": None, "speed_limits": None,
                             "prohibited_transitions": None, "routes": None, "destinations": None,
                             "geometry": wkb([pt(i, j), pt(i + di, j + dj)])})
    return rows


def _stream(pqt, root, **kw):
    """Streaming builder at the 64-tile size, gentle on a shared host (2 workers, 1 GB)."""
    from opennav.tiles.stream import build_tiles_streaming
    if (root / "manifest.json").exists():
        return None
    t0 = perf_counter()
    build_tiles_streaming(pqt, root, tile_target_edges=16_000, workers=2, memory_mb=1024, log=lambda *_: None,
                          **kw)
    return perf_counter() - t0


def _key_index(store):
    import numpy as np
    keys, tiles, locs = [], [], []
    for t in range(store.n_tiles):
        k = np.array(store.load(t).c["edge_key"])
        keys.append(k)
        tiles.append(np.full(len(k), t, dtype=np.int64))
        locs.append(np.arange(len(k), dtype=np.int64))
    keys, tiles, locs = (np.concatenate(v) for v in (keys, tiles, locs))
    order = np.argsort(keys)
    keys, tiles, locs = keys[order], tiles[order], locs[order]

    def where(k):
        i = int(np.searchsorted(keys, k))
        if i >= len(keys) or int(keys[i]) != k:
            raise KeyError(k)
        return int(tiles[i]), int(locs[i])
    return where


def p8(args):
    """Design P8 on the production path (national@1: `--order canonical --traffic anchored`, docs/tile-usage.md):
    Atlanta built alone vs Atlanta inside a package that also holds a second, denser synthetic metro (its own
    anchor). Atlanta's stored traffic columns must be bit-identical by edge key, and P2 ETAs unchanged, both
    with independent snaps and with the alone-package snaps translated by key. For contrast, the global
    traffic model (`--order canonical`, one normaliser) on the same two-metro input."""
    import numpy as np
    import pyarrow as pa
    import pyarrow.parquet as pq
    from opennav.data.regions import REGIONS
    from opennav.engine.native import region_dir
    from opennav.tiles import TileStore
    from opennav.tiles.native import NativeTileRouter
    from opennav.tiles.native_pages import prepare_pages
    out = _gates(args.root)
    doc = json.loads((out / "corpus.json").read_text())
    work = Path(args.root) / "p8n"
    work.mkdir(exist_ok=True)
    t0 = perf_counter()
    src = region_dir("atlanta") / "segments.parquet"
    syn_rows = synthetic_metro()
    syn_pq = work / "synthetic.parquet"
    if not syn_pq.exists():
        pq.write_table(pa.Table.from_pylist(syn_rows), syn_pq)
    lons = [x for r in syn_rows for x in _wkb_xy(r["geometry"])[0::2]]
    lats = [y for r in syn_rows for y in _wkb_xy(r["geometry"])[1::2]]
    syn_box = (min(lons) - 1e-4, min(lats) - 1e-4, max(lons) + 1e-4, max(lats) + 1e-4)
    atl_box = tuple(REGIONS["atlanta"])
    assert not (syn_box[0] <= atl_box[2] and syn_box[2] >= atl_box[0] and syn_box[1] <= atl_box[3]
                and syn_box[3] >= atl_box[1]), "the synthetic metro must not meet the Atlanta anchor"
    anchors = [("atlanta", atl_box), ("synthetic", syn_box)]
    pkgs = {"alone": (src, dict(national=True, anchors=anchors[:1])),
            "both": ([src, syn_pq], dict(national=True, anchors=anchors)),
            "both-global": ([src, syn_pq], dict(order="canonical"))}
    rep = dict(synthetic_rows=len(syn_rows), atlanta_anchor=atl_box, synthetic_anchor=syn_box, builds={})
    for name, (pqt, kw) in pkgs.items():
        root = work / name
        secs = _stream(pqt, root, **kw)
        pages = work / f"{name}-pages"
        if not (pages / "index.json").exists():
            t1 = perf_counter()
            prepare_pages(TileStore(root), pages, fine_bounds=True, snap_index=True, transit_core=True)
            rep["builds"][f"{name}-prepare_s"] = perf_counter() - t1
        m = TileStore(root).manifest
        rep["builds"][name] = dict(build_s=secs, tiles=len(m["tiles"]), totals=m["totals"],
                                   proj_lat0=m["proj_lat0"], builder=m.get("builder"),
                                   traffic_domains=m.get("traffic_domains"))
    # 1) stored columns of every Atlanta edge, by key, bit for bit
    ref = _columns_by_key(TileStore(work / "alone"))
    for name in ("both", "both-global"):
        got = _columns_by_key(TileStore(work / name))
        pos = np.searchsorted(got["key"], ref["key"])
        posc = np.minimum(pos, len(got["key"]) - 1)
        found = (pos < len(got["key"])) & (got["key"][posc] == ref["key"])
        diffs = {c: int((~found | (got[c][posc].view(np.int64) != ref[c].view(np.int64))).sum())
                 for c in ("urban", "inbound", "dist_core_km")}
        extra = np.setdiff1d(got["key"], ref["key"])
        rest = np.isin(got["key"], extra)
        rep[f"columns-{name}"] = dict(atlanta_edges=len(ref["key"]), missing=int((~found).sum()), differing=diffs,
                                      other_edges=int(rest.sum()),
                                      other_edges_nonzero_urban=int((got["urban"][rest] != 0).sum()))
    # 2) ETAs on the P2 pairs
    trips = doc["p2"][:args.limit] if args.limit else doc["p2"]
    routers = {n: NativeTileRouter(TileStore(work / n), cache_bytes=64_000_000, pages=work / f"{n}-pages")
               for n in pkgs}
    base = [_eta(routers["alone"], t) for t in trips]
    for name in ("both", "both-global"):
        r, where = routers[name], _key_index(routers[name].store)
        sample = trips if name == "both" else trips[:1000]
        indep = dict(trips=len(sample), compared=0, identical=0, eta_differs=0, path_differs=0, snap_differs=0,
                     status_differs=0, both_failed=0, max_rel_eta=0.0)
        moved = dict(compared=0, identical=0, eta_differs=0, path_differs=0, max_rel_eta=0.0)
        for t, b in zip(sample, base):
            got = _eta(r, t)
            if got["status"] != b["status"]:
                indep["status_differs"] += 1
                continue
            if b["status"] != "ok":
                indep["both_failed"] += 1
                continue
            for d, g in ((indep, got), (moved, _eta(r, t, snaps=b["snap_objs"], where=where))):
                d["compared"] += 1
                d["identical"] += (g["path"], g["duration_s"], g["distance_m"]) == \
                    (b["path"], b["duration_s"], b["distance_m"])
                d["eta_differs"] += g["duration_s"] != b["duration_s"]
                d["path_differs"] += g["path"] != b["path"]
                d["max_rel_eta"] = max(d["max_rel_eta"], _rel(g["duration_s"], b["duration_s"]))
            indep["snap_differs"] += got["snaps"] != b["snaps"]
        rep[f"eta-{name}"] = dict(independent_snaps=indep, alone_snaps_by_key=moved)
    rep.update(trips=len(trips), base_status={s: sum(b["status"] == s for b in base)
                                              for s in ("ok", "no-road", "unreachable")},
               seconds=perf_counter() - t0)
    (out / "p8.json").write_text(json.dumps(rep, default=str))
    return rep


def _wkb_xy(blob):
    import struct
    n = struct.unpack_from("<I", blob, 5)[0]
    return struct.unpack_from(f"<{2 * n}d", blob, 9)


def _columns_by_key(store):
    """Stored traffic columns of every edge, as arrays sorted by edge key."""
    import numpy as np
    parts = {c: [] for c in ("key", "urban", "inbound", "dist_core_km")}
    for t in range(store.n_tiles):
        c = store.load(t).c
        parts["key"].append(np.array(c["edge_key"]))
        for name in ("urban", "inbound", "dist_core_km"):
            parts[name].append(np.array(c[name], dtype=np.float64))
    out = {k: np.concatenate(v) for k, v in parts.items()}
    order = np.argsort(out["key"], kind="stable")
    return {k: v[order] for k, v in out.items()}


def _eta(router, t, snaps=None, where=None):
    from opennav.tiles import SnapError
    from opennav.tiles.router import EdgeRef, TileSnap
    if snaps is None:
        try:
            src, dst = router.snap(*t["o"]), router.snap(*t["d"])
        except SnapError:
            return dict(status="no-road")
    else:
        src, dst = (TileSnap(s.lat, s.lon, s.dist_m, [(EdgeRef(*where(e.key), e.key), f) for e, f in s.edges])
                    for s in snaps)
    res, _ = tile_result(router, src, dst, t["departure"], t["traffic"])
    res.update(snaps=[snap_sig(src), snap_sig(dst)], snap_objs=(src, dst))
    return res


def g2(args):
    """Build from the Atlanta parquet twice (original and shuffled row order): tiles must be byte-identical.
    Measured for the in-memory builder (oracle row order) and for the streaming builder's `--order canonical`."""
    import pyarrow.parquet as pq
    import numpy as np
    from opennav.engine.native import region_dir
    from opennav.tiles import build_tiles_from_parquet
    work = Path(args.root) / "g2"
    work.mkdir(exist_ok=True)
    src = region_dir("atlanta") / "segments.parquet"
    shuffled = work / "shuffled.parquet"
    if not shuffled.exists():
        table = pq.read_table(src)
        perm = np.random.default_rng(args.seed).permutation(table.num_rows)
        pq.write_table(table.take(perm), shuffled)
        del table
    prev = json.loads((_gates(args.root) / "g2.json").read_text()) if (_gates(args.root) / "g2.json").exists() else {}
    rep = dict(shuffle_seed=args.seed)
    for mode in ("in-memory", "streaming-canonical"):
        r = dict(prev.get(mode, {}))
        for name, pqt in (("original", src), ("shuffled", shuffled)):
            root = work / (name if mode == "in-memory" else f"{mode}-{name}")
            if not (root / "manifest.json").exists():
                t0 = perf_counter()
                if mode == "in-memory":
                    build_tiles_from_parquet(pqt, root, tile_target_edges=16_000, data_version="atlanta-g2",
                                             log=lambda *_: None)
                else:
                    _stream(pqt, root, order="canonical", data_version="atlanta-g2")
                r[f"{name}_build_s"] = perf_counter() - t0
        ma, mb = (json.loads((work / (n if mode == "in-memory" else f"{mode}-{n}") / "manifest.json").read_text())
                  for n in ("original", "shuffled"))
        sa, sb = [t["sha256"] for t in ma["tiles"]], [t["sha256"] for t in mb["tiles"]]
        r.update(tiles=len(sa), tiles_b=len(sb), identical_tiles=sum(a == b for a, b in zip(sa, sb)),
                 differing_tiles=[i for i, (a, b) in enumerate(zip(sa, sb)) if a != b],
                 manifest_hash_equal=ma["manifest_hash"] == mb["manifest_hash"], totals=ma["totals"],
                 byte_identical=sa == sb and ma["manifest_hash"] == mb["manifest_hash"])
        rep[mode] = r
    (_gates(args.root) / "g2.json").write_text(json.dumps(rep))
    return rep


def report(args):
    """Merge every phase into the gate table (counts, never dropped denominators)."""
    out = _gates(args.root)
    doc = json.loads((out / "corpus.json").read_text())
    orc = _oracle_records(out)
    matched_ = json.loads((out / "matched.json").read_text()) if (out / "matched.json").exists() else {}
    rep = dict(corpus=dict(p2=len(doc["p2"]), g4=len(doc["g4"]), p3_items=len(doc["p3_items"]),
                           generation=doc["generation"], near_cut_tries=doc["near_cut_tries"]))
    for cut in CUTS:
        p = out / f"native-t{cut}.json"
        if not p.exists():
            rep[f"t{cut}"] = "not run"
            continue
        nat = json.loads(p.read_text())
        res, snaps = nat["results"], nat["snaps"]
        c = dict(native=nat["report"])
        # P2 per set
        p2 = {}
        for i, item in enumerate(doc["p2"]):
            rid = f"p2:{i}"
            t, o = res.get(rid), orc.get(rid)
            s = p2.setdefault(item["set"], dict(n=0, missing_oracle=0, snap_differs=0, crossings={}))
            s["n"] += 1
            if o is None:
                s["missing_oracle"] += 1
                continue
            if t["status"] == "no-road" or o["status"] == "no-road":
                v = "same-no-road" if t["status"] == o["status"] else "outcome-mismatch"
            elif not all(same_snap(a, b) for a, b in zip(t["snaps"], o["snaps"])):
                s["snap_differs"] += 1
                m = matched_.get(f"{rid}|{json.dumps(t['snaps'])}")
                v = ("snap-differs:" + classify(t, m)) if m else "snap-differs:not-matched"
            else:
                v = classify(t, o)
            s[v] = s.get(v, 0) + 1
            if t.get("status") == "ok":
                k = stratum(t["crossings"])
                s["crossings"][k] = s["crossings"].get(k, 0) + 1
            if v not in ("match", "same-failure", "same-no-road"):
                s.setdefault("examples", []).append(rid) if len(s.get("examples", [])) < 10 else None
        c["P2"] = p2
        c["P5"] = _p5(doc, res, orc)
        # P3
        p3 = dict(bans=len(doc["p3"][str(cut)]["bans"]), restricted_entries=len(doc["p3"][str(cut)]["restricted_entries"]))
        mine = {tuple(x) for kind in ("bans", "restricted_entries") for x in doc["p3"][str(cut)][kind]}
        verdicts = {}
        for i, item in enumerate(doc["p3_items"]):
            if (item["fe"], item["te"]) not in mine:
                continue
            rid = f"p3:{i}"
            o = orc.get(rid)
            v = "missing-oracle" if o is None else classify(res[rid], o)
            verdicts[v] = verdicts.get(v, 0) + 1
        p3["verdicts"] = verdicts
        c["P3"] = p3
        # P4
        p4 = {}
        for kind in ("p4", f"p4n{cut}"):
            s = dict(n=0, identical=0, tie_flagged=0, differs=0, same_no_road=0, outcome_differs=0, missing_oracle=0,
                     differing=[])
            for rid, t in snaps.items():
                if not rid.startswith(kind + ":"):
                    continue
                s["n"] += 1
                o = orc.get(rid)
                if o is None:
                    s["missing_oracle"] += 1
                    continue
                if t["status"] != "ok" or o["status"] != "ok":
                    s["same_no_road" if t["status"] == o["status"] else "outcome_differs"] += 1
                    continue
                if same_snap(t["snap"], o["snap"]):
                    s["identical"] += 1
                elif t["tie"]:
                    s["tie_flagged"] += 1
                    s["differing"].append(rid)
                else:
                    s["differs"] += 1
                    s["differing"].append(rid)
            s["differing"] = s["differing"][:20]
            p4["random" if kind == "p4" else "within-10m-of-cut"] = s
        c["P4"] = p4
        for name in ("p1",):
            q = out / f"{name}-t{cut}.json"
            c["P1"] = json.loads(q.read_text()) if q.exists() else "not run"
        rep[f"t{cut}"] = c
    for name in ("p6", "p8", "g2"):
        q = out / f"{name}.json"
        rep[name] = json.loads(q.read_text()) if q.exists() else "not run"
    (out / "report.json").write_text(json.dumps(rep, indent=1))
    return rep


def _p5(doc, res, orc):
    worst = dict(eta=0.0, distance=0.0, n=0, over=0)
    for i in range(len(doc["p2"])):
        t, o = res.get(f"p2:{i}"), orc.get(f"p2:{i}")
        if not t or not o or t.get("status") != "ok" or o.get("status") != "ok" or t["path"] != o["path"]:
            continue
        worst["n"] += 1
        e, d = _rel(t["duration_s"], o["duration_s"]), _rel(t["distance_m"], o["distance_m"])
        worst["eta"], worst["distance"] = max(worst["eta"], e), max(worst["distance"], d)
        worst["over"] += e > REL_TOL or d > REL_TOL
    return worst



# --------------------------------------------------------------------------- graph build 2: G2 with one builder
def _atlanta_graph(root, profile="car@1"):
    """`build_graph` (graph build 2) of the local Atlanta segments, cached under ROOT (never in the shared
    region directory, whose graph.pkl other work still uses)."""
    from opennav.engine import access as A
    from opennav.engine.graph import RoadGraph, build_graph, graph_is_current
    from opennav.engine.native import region_dir
    path = Path(root) / f"atl-{profile.split('@')[0]}.pkl"
    if path.exists():
        g = RoadGraph.load(path)
        if graph_is_current(g):
            return g, 0.0
    t0 = perf_counter()
    g = build_graph(region_dir("atlanta") / "segments.parquet", log=lambda *_: None, profile=A.get_profile(profile))
    secs = perf_counter() - t0
    g.save(path)
    return g, secs


def _shift_stats(old, new):
    """Node coordinate shift between graph builds 1 and 2 (same node numbering: first appearance)."""
    import numpy as np
    from opennav.engine.graph import haversine
    assert old.n_nodes == new.n_nodes and np.array_equal(old.src, new.src) and np.array_equal(old.dst, new.dst)
    d = haversine(old.node_lat, old.node_lon, new.node_lat, new.node_lon)
    moved = d > 0
    q = np.quantile(d[moved], [0.5, 0.9, 0.99]) if moved.any() else [0, 0, 0]
    same_geom = all(np.array_equal(getattr(old, f), getattr(new, f)) for f in ("geom", "geom_off", "length_m",
                                                                              "bearing_start", "bearing_end"))
    return dict(nodes=int(old.n_nodes), moved=int(moved.sum()), median_m=float(q[0]), p90_m=float(q[1]),
                p99_m=float(q[2]), max_m=float(d.max()), over_1m=int((d > 1).sum()), over_0_1m=int((d > 0.1).sum()),
                bitwise_moved_lat=int((old.node_lat != new.node_lat).sum()),
                bitwise_moved_lon=int((old.node_lon != new.node_lon).sum()),
                edge_geometry_lengths_bearings_identical=bool(same_geom),
                median_lat_old=float(np.median(old.node_lat)), median_lat_new=float(np.median(new.node_lat)))


def _same_tiles(a, b):
    ma, mb = (json.loads((p / "manifest.json").read_text()) for p in (a, b))
    sa, sb = [t["sha256"] for t in ma["tiles"]], [t["sha256"] for t in mb["tiles"]]
    return dict(tiles=len(sa), tiles_b=len(sb), identical_tiles=sum(x == y for x, y in zip(sa, sb)),
                manifest_hash_equal=ma["manifest_hash"] == mb["manifest_hash"],
                byte_identical=sa == sb and ma["manifest_hash"] == mb["manifest_hash"])


def g2c(args):
    """G2 after graph build 2: the in-memory builder (oracle) and the streaming builder (default = canonical),
    each from the original and a shuffled parquet (seed 56), at the 64-tile size; P1 of the streaming package
    against the new oracle; and the node coordinate shift of graph build 2 against the region's graph.pkl
    when that is still a graph build 1."""
    import numpy as np
    import pyarrow.parquet as pq
    from opennav.engine.graph import RoadGraph, graph_is_current
    from opennav.engine.native import region_dir
    from opennav.tiles import TileStore, build_tiles_from_parquet, check_build_parity, parity_ok
    work = Path(args.root) / "g2c"
    work.mkdir(parents=True, exist_ok=True)
    out = _gates(args.root)
    rep = json.loads((out / "g2c.json").read_text()) if (out / "g2c.json").exists() else {}
    g, secs = _atlanta_graph(args.root)
    rep.setdefault("graph_build_s", secs)
    old = RoadGraph.load(region_dir("atlanta") / "graph.pkl")
    if not graph_is_current(old):
        rep["coordinate_shift"] = _shift_stats(old, g)
    del old
    src = region_dir("atlanta") / "segments.parquet"
    shuffled = work / "shuffled.parquet"
    if not shuffled.exists():
        table = pq.read_table(src)
        pq.write_table(table.take(np.random.default_rng(args.seed).permutation(table.num_rows)), shuffled)
        del table
    for name, pqt in (("original", src), ("shuffled", shuffled)):
        for mode in ("mem", "stream"):
            root = work / f"{mode}-{name}"
            if (root / "manifest.json").exists():
                continue
            t0 = perf_counter()
            if mode == "mem":
                build_tiles_from_parquet(pqt, root, tile_target_edges=16_000, data_version="atlanta-g2",
                                         log=lambda *_: None)
            else:
                _stream(pqt, root, data_version="atlanta-g2")
            rep[f"{mode}-{name}_build_s"] = perf_counter() - t0
            (out / "g2c.json").write_text(json.dumps(rep))
    rep["in-memory: original vs shuffled"] = _same_tiles(work / "mem-original", work / "mem-shuffled")
    rep["streaming: original vs shuffled"] = _same_tiles(work / "stream-original", work / "stream-shuffled")
    rep["in-memory vs streaming (original)"] = _same_tiles(work / "mem-original", work / "stream-original")
    t0 = perf_counter()
    p1 = check_build_parity(TileStore(work / "stream-original", verify="full"), g)
    rep["p1_stream_vs_oracle"] = dict(p1, ok=parity_ok(p1), seconds=perf_counter() - t0)
    (out / "g2c.json").write_text(json.dumps(rep, default=str))
    return rep


# --------------------------------------------------------------------------- P7 on tiles (car@1 and hgv@1)
def _p7_pairs(graph, n, seed=56007):
    """As the monolithic P7 run (docs/access-profiles.md): random graph nodes jittered by up to 0.0004 deg;
    even pairs free flow, odd pairs Tue 2026-11-17 08:00 local (-05:00)."""
    rng = random.Random(seed)

    def pt():
        i = rng.randrange(graph.n_nodes)
        return (round(float(graph.node_lat[i]) + rng.uniform(-4e-4, 4e-4), 8),
                round(float(graph.node_lon[i]) + rng.uniform(-4e-4, 4e-4), 8))
    return [dict(o=pt(), d=pt(), departure=None if i % 2 == 0 else "2026-11-17T08:00:00-05:00",
                 traffic=i % 2 == 1) for i in range(n)]


def _p7_package(args, profile):
    from opennav.tiles import TileStore, check_build_parity, parity_ok
    from opennav.tiles.native_pages import prepare_pages
    from opennav.tiles.snap import SnapOrder, write_snap_order
    work = Path(args.root) / "p7t"
    work.mkdir(parents=True, exist_ok=True)
    root, pages = work / profile.split("@")[0], work / f"{profile.split('@')[0]}-pages"
    info = {}
    g, info["graph_build_s"] = _atlanta_graph(args.root, profile)
    if not (root / "manifest.json").exists():
        t0 = perf_counter()
        _stream(region_dir_segments(), root, data_version="atlanta-p7", profile=profile)
        info["build_s"] = perf_counter() - t0
    store = TileStore(root)
    if not SnapOrder.exists(store):
        write_snap_order(g, root)
    p1f = _gates(args.root) / f"p7t-p1-{profile.split('@')[0]}.json"
    if not p1f.exists():
        t0 = perf_counter()
        p1 = check_build_parity(TileStore(root, verify="full"), g)
        p1f.write_text(json.dumps(dict(p1, ok=parity_ok(p1), seconds=perf_counter() - t0), default=str))
    if not (pages / "index.json").exists():
        t0 = perf_counter()
        prepare_pages(TileStore(root), pages, fine_bounds=True, snap_index=True, transit_core=True)
        info["prepare_s"] = perf_counter() - t0
    return g, root, pages, info


def region_dir_segments():
    from opennav.engine.native import region_dir
    return region_dir("atlanta") / "segments.parquet"


def p7t(args):
    """P7 on tiles: `--profile` car@1 or hgv@1, its own streaming package (64-tile size), prepared sidecar and
    snap order; the same 1,000 pairs (`--pairs`) routed by the monolithic oracle of that profile and by the
    native tile router, each tile route also checked by the runtime PathGuard (mode all) and against the
    profile's monolithic edge and turn sets. Resumable (JSONL per side)."""
    import numpy as np
    from opennav.engine.profile import CostModel, Params
    from opennav.engine.search import Router
    from opennav.tiles import SnapError, TileStore, edge_key
    from opennav.tiles.native import NativeTileRouter
    profile = args.profile
    name = profile.split("@")[0]
    out = _gates(args.root)
    g, root, pages, info = _p7_package(args, profile)
    pairs_f = out / "p7t-pairs.json"
    if not pairs_f.exists():
        car, _ = _atlanta_graph(args.root)
        pairs_f.write_text(json.dumps(_p7_pairs(car, args.pairs)))
    pairs = json.loads(pairs_f.read_text())
    keys = np.array([edge_key(g.seg_ids[g.seg_idx[e]], int(g.piece_idx[e]), bool(g.forward[e]))
                     for e in range(g.n_edges)], dtype=np.uint64)
    res = {}
    for side in ("oracle", "tiles"):
        path = out / f"p7t-{name}-{side}.jsonl"
        done = {}
        if path.exists():
            done = {r["id"]: r for r in map(json.loads, path.read_text().splitlines()) if r}
        if side == "oracle":
            router = Router(g, CostModel(g, Params.load()))
        else:
            router = NativeTileRouter(TileStore(root), pages=pages, cache_bytes=args.cache_bytes, profile=profile,
                                      path_check="all")
            sk, arcs, _ = mono_index(g)
            mono = MonoChecker(sk, arcs)
            mono_bad = 0
        t0, c0 = perf_counter(), process_time()
        with path.open("a") as stream:
            for i, t in enumerate(pairs):
                rid = f"p7:{i}"
                if rid in done:
                    continue
                rec = dict(id=rid)
                if side == "oracle":
                    try:
                        src, dst = router.snap(*t["o"]), router.snap(*t["d"])
                    except ValueError:
                        rec.update(status="no-road")
                    else:
                        rec.update(oracle_result(router, src, dst, t["departure"], t["traffic"]),
                                   snaps=[snap_sig(src, lambda e: int(keys[e])), snap_sig(dst, lambda e: int(keys[e]))])
                else:
                    try:
                        src, dst = router.snap(*t["o"]), router.snap(*t["d"])
                    except SnapError:
                        rec.update(status="no-road")
                    else:
                        r, route = tile_result(router, src, dst, t["departure"], t["traffic"])
                        rec.update(r, snaps=[snap_sig(src), snap_sig(dst)], tie=bool(src.tie or dst.tie))
                        if route is not None:
                            rec["mono_violations"] = mono.violations([e.key for e in route.edges])
                            mono_bad += bool(rec["mono_violations"])
                stream.write(json.dumps(rec) + "\n")
                stream.flush()
                done[rid] = rec
        res[side] = dict(n=len(done), wall_s=perf_counter() - t0, cpu_s=process_time() - c0)
        if side == "tiles":
            res[side].update(path_guard=router.path_guard.stats(), mono_violating_routes=mono_bad)
        del router
    rep = dict(profile=profile, package=info, **res)
    (out / f"p7t-{name}.json").write_text(json.dumps(rep, default=str))
    return rep


def p7report(args):
    """Compare each profile's tile results with its own oracle (P2 rules), and car vs hgv."""
    out = _gates(args.root)
    rep = {}
    recs = {}
    for name in ("car", "hgv"):
        o = {r["id"]: r for r in map(json.loads, (out / f"p7t-{name}-oracle.jsonl").read_text().splitlines()) if r}
        t = {r["id"]: r for r in map(json.loads, (out / f"p7t-{name}-tiles.jsonl").read_text().splitlines()) if r}
        recs[name] = (o, t)
        verdicts = {}
        snap_diff = ties = 0
        worst = 0.0
        for rid, orc in o.items():
            tl = t.get(rid)
            if tl is None:
                v = "missing"
            elif orc["status"] == "no-road" or tl["status"] == "no-road":
                v = "same-failure (no road)" if orc["status"] == tl["status"] else "outcome-mismatch"
            else:
                same = all(same_snap(a, b) for a, b in zip(tl["snaps"], orc["snaps"]))
                snap_diff += not same
                ties += bool(tl.get("tie"))
                v = classify(tl, orc) if same else "snap-differs"
                if v == "match":
                    worst = max(worst, abs(tl["cost"] - orc["cost"]))
            verdicts[v] = verdicts.get(v, 0) + 1
        statuses = {s: sum(r["status"] == s for r in o.values()) for s in ("ok", "no-road", "unreachable")}
        meta = json.loads((out / f"p7t-{name}.json").read_text()) if (out / f"p7t-{name}.json").exists() else {}
        p1 = json.loads((out / f"p7t-p1-{name}.json").read_text())
        rep[name] = dict(pairs=len(o), verdicts=verdicts, oracle_status=statuses, snap_differs=snap_diff,
                         tie_flagged=ties, worst_match_cost_diff_s=worst, p1_ok=p1.get("ok"),
                         p1=p1, run=meta)
    (oc, _), (oh, _) = recs["car"], recs["hgv"]
    both = [rid for rid in oc if oc[rid]["status"] == "ok" and oh.get(rid, {}).get("status") == "ok"]
    rep["car_vs_hgv"] = dict(both_routed=len(both), different_path=sum(oc[r]["path"] != oh[r]["path"] for r in both),
                             car_only=sum(oc[r]["status"] == "ok" and oh[r]["status"] != "ok" for r in oc),
                             hgv_only=sum(oh[r]["status"] == "ok" and oc[r]["status"] != "ok" for r in oh))
    (out / "p7t-report.json").write_text(json.dumps(rep, default=str))
    return rep


# --------------------------------------------------------------------------- R5 at scale: multi-state snaps
def r5ms(args):
    """Snaps of the multi-state package (national@1, per-area projection latitude, R5) against each metro's
    monolithic oracle (graph build 2 of the clip: the multi-state rows whose bbox meets the anchor box). Points:
    the endpoints of the earlier parity trips (ms-results/{atl,clt}-trips.csv) plus `--pairs` random clip nodes
    jittered by up to 0.0002 deg inside the anchor box. Snapping only (no snap-order sidecar). Python tile snap,
    or with `--pages` the native router over that prepared sidecar (snap.bin v2: the Rust snap), each point then
    also checked bit for bit against the Python tile snap (`python_differs`)."""
    import csv
    import numpy as np
    from opennav.engine.graph import RoadGraph, build_graph, graph_is_current
    from opennav.engine.search import Router
    from opennav.tiles import SnapError, TileRouter, TileStore, edge_key
    data = Path(args.ms_data)
    pkg = Path(args.ms_pkg) if args.ms_pkg else data / "ms-pkg"
    store = TileStore(pkg)
    python = TileRouter(store, cache_bytes=400_000_000)
    router = python
    if args.pages:
        from opennav.tiles.native import NativeTileRouter
        router = NativeTileRouter(store, cache_bytes=200_000_000, pages=args.pages)
    doms = {d["name"]: d for d in store.manifest["traffic_domains"]}
    rep = dict(package=str(pkg), pages=args.pages, native_snap=bool(getattr(router.snap_pages, "native", False)),
               package_proj_lat0=store.proj_lat0, proj_rule=store.proj_rule,
               snap_order_sidecar=router.snap_order is not None)
    for metro, short in (("atlanta", "atl"), ("charlotte", "clt")):
        t0 = perf_counter()
        gpath = Path(args.root) / f"{metro}-clip-graph.pkl"
        g = RoadGraph.load(gpath) if gpath.exists() else None
        if g is None or not graph_is_current(g):
            g = build_graph(data / "clips" / f"{metro}.parquet", log=lambda *_: None)
            g.save(gpath)
        orc = Router(g)
        keys = np.array([edge_key(g.seg_ids[g.seg_idx[e]], int(g.piece_idx[e]), bool(g.forward[e]))
                         for e in range(g.n_edges)], dtype=np.uint64)
        dom = doms[metro]
        w, so, e, n = dom["bbox"]
        pts = []
        with open(data / "ms-results" / f"{short}-trips.csv", newline="") as f:
            for r in csv.DictReader(f):
                pts += [(float(r["origin_lat"]), float(r["origin_lon"])),
                        (float(r["destination_lat"]), float(r["destination_lon"]))]
        n_trip_pts = len(pts)
        rng = random.Random(args.seed)
        while len(pts) < n_trip_pts + args.pairs:
            i = rng.randrange(g.n_nodes)
            lat, lon = float(g.node_lat[i]) + rng.uniform(-2e-4, 2e-4), float(g.node_lon[i]) + rng.uniform(-2e-4, 2e-4)
            if so <= lat <= n and w <= lon <= e:
                pts.append((round(lat, 8), round(lon, 8)))
        c = dict(points=len(pts), trip_endpoints=n_trip_pts, random=len(pts) - n_trip_pts, identical=0,
                 no_road_both=0, outcome_differs=0, differs=0, differs_tie_flagged=0, tie_flagged_identical=0,
                 fraction_only=0, other_edges=0, max_frac_diff=0.0, oracle_lat0=float(np.median(g.node_lat)),
                 anchor_lat0=dom["lat0"], python_differs=0, examples=[])
        for p in pts:
            if router is not python:
                def outcome(r):
                    try:
                        return r.snap(*p)
                    except SnapError:
                        return None
                c["python_differs"] += outcome(router) != outcome(python)
            try:
                os_ = orc.snap(*p)
                a = snap_sig(os_, lambda x: int(keys[x]))
            except ValueError:
                a = None
            try:
                ts = router.snap(*p)
                b, tie = snap_sig(ts), bool(ts.tie)
            except SnapError:
                b, tie = None, False
            if a is None or b is None:
                if a is None and b is None:
                    c["no_road_both"] += 1
                else:
                    c["outcome_differs"] += 1
                continue
            if same_snap(a, b):
                c["identical"] += 1
                c["tie_flagged_identical"] += tie
                continue
            c["differs"] += 1
            c["differs_tie_flagged"] += tie
            if [k for k, _ in a] == [k for k, _ in b]:
                c["fraction_only"] += 1
                c["max_frac_diff"] = max(c["max_frac_diff"], max(abs(x - y) for (_, x), (_, y) in zip(a, b)))
            else:
                c["other_edges"] += 1
            if len(c["examples"]) < 10:
                c["examples"].append(dict(point=p, oracle=a, tile=b, tie=tie))
        c["seconds"] = perf_counter() - t0
        rep[metro] = c
        del g, orc, keys
    (_gates(args.root) / (args.out or "r5ms.json")).write_text(json.dumps(rep, default=str))
    return rep

def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("phase", choices=["corpus", "oracle", "native", "matched", "p1", "p6", "p8", "g2", "report",
                                                  "g2c", "p7t", "p7report", "r5ms"])
    parser.add_argument("root", type=Path)
    parser.add_argument("--seed", type=int, default=56)
    parser.add_argument("--tiles", type=int, default=64, choices=CUTS)
    parser.add_argument("--shard", default="0/1")
    parser.add_argument("--per-stratum", type=int, default=1000)
    parser.add_argument("--near-cut", type=int, default=1000)
    parser.add_argument("--g4-extra", type=int, default=5000)
    parser.add_argument("--p4-random", type=int, default=18000)
    parser.add_argument("--p4-near", type=int, default=2000)
    parser.add_argument("--cache-bytes", type=int, default=64_000_000)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--profile", default="car@1", choices=["car@1", "hgv@1"])
    parser.add_argument("--pairs", type=int, default=1000)
    parser.add_argument("--ms-data", default=str(Path.home() / "opennav-data"),
                        help="r5ms: directory holding ms-pkg/, clips/ and ms-results/")
    parser.add_argument("--ms-pkg", help="r5ms: the multi-state package (default MS_DATA/ms-pkg)")
    parser.add_argument("--pages", help="r5ms: snap through the native router over this prepared sidecar")
    parser.add_argument("--out", help="r5ms: output file name under ROOT/gates (default r5ms.json)")
    parser.add_argument("--graph", type=Path,
                        help="corpus, oracle, matched, p1: the monolithic oracle graph (default: the region's graph.pkl, "
                             "which may predate graph build 2; build packages from the same graph with "
                             "`native_tiles_atlanta build --graph`)")
    args = parser.parse_args()
    global GRAPH_PATH
    GRAPH_PATH = args.graph
    for name in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ[name] = "1"
    phase = globals()[args.phase]
    t0, c0 = perf_counter(), process_time()
    rep = phase(args)
    if isinstance(rep, dict) and args.phase != "report":
        rep = dict(rep, phase_wall_s=perf_counter() - t0, phase_cpu_s=process_time() - c0)
    text = json.dumps(rep, indent=1, default=str)
    print(text if args.phase != "report" else text[:20000])


if __name__ == "__main__":
    main()
