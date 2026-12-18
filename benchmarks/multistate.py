"""Multi-state package measurements: docs/national-tiles.md work-plan step 8 (G7a, G7b, G8, G6 proxy, P8).

Results and commands are in docs/multistate-results.md. Every phase is offline and runs in its own process:

    clip      SRC.parquet OUT.parquet --bbox W,S,E,N     rows whose bbox meets the box (the rows a region fetch
                                                       keeps, and the rows an anchor replays)
    prepare   PKG PAGES [--bounds-cell DEG ...]         native query sidecar: pages, snap blocks, transit cores,
                                                       lower-bound graph (timed)
    bounds    PKG PAGES --bounds-cell DEG [--major-cell DEG] [--no-traffic]
                                                       recompute only the lower-bound graph of a sidecar (v1/v2)
    trips     PKG OUT.csv --n N [--bbox ...]             trips stratified by great-circle length
    stress    PKG OUT.csv [--coast N --islands N]       worst-case trips: coast-to-coast (farthest west x farthest
                                                       east) and island pairs (one end on a small disconnected
                                                       road component; `island_in` makes the search exhaust the
                                                       main component)
    native    PKG PAGES TRIPS.csv OUT.json              native tile router, one process; per-trip CPU, latency,
                                                       logical and OS bytes read; failures counted
    oracle    TRIPS.csv NATIVE.json OUT.json --parquet P | --graph G
                                                       monolithic Router on a clip: independent snaps and
                                                       replayed native snaps (matched)
    compare   A.json B.json                             route signatures of two runs of the same trips
    columns   PKG_A PKG_B [--bbox ...]                  P8 on stored columns: A's edges looked up in B by key
    diskread  FILE                                      uncached random-read rate (Windows: FILE_FLAG_NO_BUFFERING,
                                                       Linux: O_DIRECT, macOS: F_NOCACHE)
    workers   PKG PAGES TRIPS.csv OUT.json --workers 2   G6 proxy: two worker processes, tree working set
    threads   PKG PAGES TRIPS.csv OUT.json --threads 1 2 thread routers in one process (shared bound graph, GIL
              [--shared-cache]                         released): wall, CPU, memory; outcomes vs the first run;
                                                       --shared-cache: one page cache of N x --cache-bytes
    gil       PKG PAGES TRIPS.csv OUT.json              share of one thread's routing wall time that holds the GIL

Nothing here is a cgroup measurement: memory figures are Windows working sets (docs/national-tiles.md 8.2).
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

T_IMPORT = time.perf_counter()

CLASSES = (("local", 0.0, 25.0), ("regional", 25.0, 150.0), ("long", 150.0, 5000.0))


def _bbox(text):
    w, s, e, n = (float(x) for x in text.split(","))
    return w, s, e, n


def haversine_km(a, b):
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * 6371.0088 * math.asin(math.sqrt(h))


# ---------------------------------------------------------------------------------------------- clip
def clip(args):
    import pyarrow.compute as pc
    import pyarrow.parquet as pq

    w, s, e, n = args.bbox
    pf = pq.ParquetFile(args.src)
    writer, rows = None, 0
    t0 = time.perf_counter()
    for i in range(pf.metadata.num_row_groups):
        t = pf.read_row_group(i)
        bb = t.column("bbox")
        m = pc.and_(pc.and_(pc.less_equal(pc.struct_field(bb, "xmin"), e), pc.greater_equal(pc.struct_field(bb, "xmax"), w)),
                    pc.and_(pc.less_equal(pc.struct_field(bb, "ymin"), n), pc.greater_equal(pc.struct_field(bb, "ymax"), s)))
        t = t.filter(m)
        if t.num_rows:
            if writer is None:
                writer = pq.ParquetWriter(args.out, t.schema)
            writer.write_table(t, row_group_size=131_072)
            rows += t.num_rows
    if writer:
        writer.close()
    return dict(rows=rows, bbox=list(args.bbox), wall_s=time.perf_counter() - t0)


# ---------------------------------------------------------------------------------------------- prepare
def prepare(args):
    import psutil
    from opennav.tiles import TileStore
    from opennav.tiles.native_pages import prepare_bounds, prepare_pages

    proc = psutil.Process()
    t0, c0 = time.perf_counter(), time.process_time()
    store = TileStore(args.pkg)
    limits = dict(max_tiles=args.max_tiles, max_ghosts=args.max_ghosts, max_groups=args.max_groups,
                  max_arcs=args.max_arcs)
    log = (lambda m: print(f"[{time.perf_counter() - t0:8.1f}s] {m}", flush=True))
    if args.phase == "bounds":
        stats = prepare_bounds(store, args.pages, cell_deg=args.bounds_cell, limits=limits, workers=args.workers,
                               log=log, major_cell_deg=args.major_cell, traffic=args.traffic)
    else:
        stats = prepare_pages(store, args.pages, fine_bounds=args.fine_bounds, snap_index=True, transit_core=True,
                              bounds_cell_deg=args.bounds_cell, bounds_limits=limits, workers=args.workers, log=log,
                              compact_pages=(3 if args.core_format == 3 else True) if args.compact else False)
    files = {f.name: f.stat().st_size for f in Path(args.pages).iterdir()}
    info = proc.memory_info()
    return dict(wall_s=time.perf_counter() - t0, cpu_s=time.process_time() - c0, tiles=store.n_tiles,
                edges=store.manifest["totals"]["edges"], package_bytes=sum(t["bytes"] for t in store.tiles),
                sidecar_files=files, sidecar_bytes=sum(files.values()),
                peak_wset_mb=getattr(info, "peak_wset", info.rss) / 1e6, **stats)


def compact_sidecar(args):
    """Landmarks for the bound graph of a v1 sidecar (in place), then a compact (v2) copy of it."""
    import psutil
    from opennav.tiles import TileStore
    from opennav.tiles.compact import convert_sidecar
    from opennav.tiles.native_pages import prepare_components, prepare_landmarks

    proc = psutil.Process()
    t0, c0 = time.perf_counter(), time.process_time()
    store = TileStore(args.pkg)
    log = (lambda m: print(f"[{time.perf_counter() - t0:8.1f}s] {m}", flush=True))
    landmarks = prepare_landmarks(store, args.src, count=args.landmarks) if args.landmarks is not None else {}
    log(f"landmarks: {landmarks}")
    if args.components:
        log(f"components: {prepare_components(store, args.src, log=log)}")
    stats = convert_sidecar(store, args.src, args.dst, log=log, workers=args.workers, core_format=args.core_format)
    files = {f.name: f.stat().st_size for f in Path(args.dst).iterdir()}
    info = proc.memory_info()
    return dict(wall_s=time.perf_counter() - t0, cpu_s=time.process_time() - c0, tiles=store.n_tiles,
                sidecar_files=files, sidecar_bytes=sum(files.values()), landmarks=landmarks,
                peak_wset_mb=getattr(info, "peak_wset", info.rss) / 1e6, **stats)


def components_sidecar(args):
    """Write `components.bin` (weak components of the search graph) into an existing sidecar, in place."""
    import psutil
    from opennav.tiles import TileStore
    from opennav.tiles.native_pages import prepare_components

    proc = psutil.Process()
    t0, c0 = time.perf_counter(), time.process_time()
    store = TileStore(args.pkg)
    log = (lambda m: print(f"[{time.perf_counter() - t0:8.1f}s] {m}", file=sys.stderr, flush=True))
    stats = prepare_components(store, args.pages, workers=args.workers, log=log)
    info = proc.memory_info()
    return dict(wall_s=time.perf_counter() - t0, cpu_s=time.process_time() - c0, tiles=store.n_tiles,
                peak_wset_mb=getattr(info, "peak_wset", info.rss) / 1e6, **stats)


# ---------------------------------------------------------------------------------------------- trips
def trips(args):
    import numpy as np
    from opennav.tiles import TileStore

    rng = np.random.default_rng(args.seed)
    store = TileStore(args.pkg)
    ext = store.extents                     # per tile: lat_min, lat_max, lon_min, lon_max
    edges = np.array([t["edges"] for t in store.tiles], dtype=np.float64)
    if args.bbox:
        w, s, e, n = args.bbox
        keep = (ext[:, 1] >= s) & (ext[:, 0] <= n) & (ext[:, 3] >= w) & (ext[:, 2] <= e)
        edges = np.where(keep, edges, 0.0)
    want = rng.multinomial(args.pool, edges / edges.sum())
    pool = []
    for t in np.flatnonzero(want):
        tile = store.load(int(t))
        lat, lon = tile.c["node_lat"], tile.c["node_lon"]
        if args.bbox:
            ok = np.flatnonzero((lat >= s) & (lat <= n) & (lon >= w) & (lon <= e))
        else:
            ok = np.arange(len(lat))
        if not len(ok):
            continue
        for i in rng.choice(ok, size=int(want[t]), replace=True):
            pool.append((round(float(lat[i]) + rng.uniform(-2e-4, 2e-4), 7),
                         round(float(lon[i]) + rng.uniform(-2e-4, 2e-4), 7)))
        del tile
    pool = np.array(pool)
    mix = [(name, lo, hi, share) for (name, lo, hi), share in zip(CLASSES, args.mix)]
    counts = [int(round(args.n * m[3] / sum(args.mix))) for m in mix]
    counts[-1] += args.n - sum(counts)
    start = datetime.fromisoformat(args.start)
    rows = []
    for (name, lo, hi, _), count in zip(mix, counts):
        got, tries = 0, 0
        while got < count:
            tries += 1
            if tries > 2000 * max(1, count):
                raise SystemExit(f"cannot draw {count} {name} trips from the pool")
            a = pool[rng.integers(len(pool))]
            # distance-targeted destination: try a few random pool points and keep the first in range
            cand = pool[rng.integers(len(pool), size=256)]
            d = np.array([haversine_km(a, b) for b in cand])
            ok = np.flatnonzero((d >= lo) & (d < hi))
            if not len(ok):
                continue
            b = cand[ok[0]]
            minute = int(rng.integers(0, 7 * 1440)) if args.minutes == 0 else len(rows) % args.minutes
            when = start + timedelta(minutes=minute)
            rows.append((len(rows), float(a[0]), float(a[1]), float(b[0]), float(b[1]), when.isoformat(), name,
                         round(float(d[ok[0]]), 3)))
            got += 1
    # `opennav batch` input columns first, so `opennav tiles measure --trips` reads the same file
    _write_trips(args.out, rows, rng)
    return dict(trips=len(rows), pool=len(pool), by_class=dict(zip([m[0] for m in mix], counts)))


TRIP_HEADER = ("id", "origin_lat", "origin_lon", "destination_lat", "destination_lon", "departure", "class", "gc_km")


def _write_trips(path, rows, rng):
    order = rng.permutation(len(rows))
    with open(path, "w", newline="") as f:
        wr = csv.writer(f)
        wr.writerow(TRIP_HEADER)
        for new, i in enumerate(order):
            wr.writerow((new, *rows[i][1:]))


def components(store):
    """Weakly connected components of the package's road graph (every tile read once): node coordinates,
    component label per node and component sizes in nodes. Weak components are what separates a trip that
    can never be routed from one that can; directed reachability inside a component is not checked."""
    import numpy as np
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components
    keys, lat, lon, src, dst = [], [], [], [], []
    for t in range(store.n_tiles):
        tile = store.load(t)
        c = tile.c
        keys.append(c["node_key"])
        lat.append(c["node_lat"])
        lon.append(c["node_lon"])
        src.append(c["node_key"][c["src_node"].astype(np.int64)])
        dst.append(c["dst_node_key"])
        del tile
    keys = np.concatenate(keys)
    lat, lon = np.concatenate(lat), np.concatenate(lon)
    uk, inv = np.unique(np.concatenate([keys] + src + dst), return_inverse=True)
    n_owned = len(keys)
    node = inv[:n_owned]
    m = sum(len(x) for x in src)
    a, b = inv[n_owned:n_owned + m], inv[n_owned + m:]
    g = coo_matrix((np.ones(m, dtype=np.int8), (a, b)), shape=(len(uk), len(uk))).tocsr()
    n_comp, label = connected_components(g, directed=True, connection="weak")
    sizes = np.bincount(label[node], minlength=n_comp)
    return dict(lat=lat, lon=lon, label=label[node], sizes=sizes, n_components=int(n_comp), n_edges=int(m))


def stress(args):
    """Worst-case trips (review WP4.2): what a uniform trip mix does not exercise.

    * `coast`: origin among the westmost `--edge-share` of the pool, destination among the eastmost: the
      longest searches the package allows (on a regional package, its longest available pairs);
    * `island_out`: origin on a small road component disconnected from the main one, destination on the main
      one: must fail fast;
    * `island_in`: the reverse: the search can exhaust the whole main component before failing, which is the
      state-limit and CPU worst case.

    Island ends are node coordinates of components with at least `--island-min-nodes` nodes (so the snap
    lands on the island, not on a nearby main-component road). Everything is written as one trips CSV with a
    `class` column; `gc_km` is the great-circle length."""
    import numpy as np
    from opennav.tiles import TileStore
    rng = np.random.default_rng(args.seed)
    store = TileStore(args.pkg)
    comp = components(store)
    lat, lon, label, sizes = comp["lat"], comp["lon"], comp["label"], comp["sizes"]
    giant = int(np.argmax(sizes))
    main_nodes = np.flatnonzero(label == giant)
    start = datetime.fromisoformat(args.start)
    rows, out = [], {"components": comp["n_components"], "main_nodes": int(sizes[giant]), "nodes": int(len(lat))}

    def add(o, d, cls):
        when = start + timedelta(minutes=int(rng.integers(0, 7 * 1440)))
        a, b = (float(lat[o]), float(lon[o])), (float(lat[d]), float(lon[d]))
        rows.append((len(rows), *a, *b, when.isoformat(), cls, round(haversine_km(a, b), 3)))

    if args.coast:
        k = max(1, int(len(main_nodes) * args.edge_share))
        by_lon = main_nodes[np.argsort(lon[main_nodes], kind="stable")]
        west, east = by_lon[:k], by_lon[-k:]
        for _ in range(args.coast):
            add(int(rng.choice(west)), int(rng.choice(east)), "coast")
        gc = [r[-1] for r in rows]
        out["coast"] = {"trips": args.coast, "gc_km_min": min(gc), "gc_km_max": max(gc),
                        "west_lon_max": float(lon[west].max()), "east_lon_min": float(lon[east].min())}
        if min(gc) < args.coast_min_km:
            out["coast"]["note"] = (f"package narrower than --coast-min-km {args.coast_min_km}: these are its "
                                    f"longest available pairs")
    if args.islands:
        cand = np.flatnonzero((sizes >= args.island_min_nodes) & (np.arange(len(sizes)) != giant))
        out["island_components"] = int(len(cand))
        if not len(cand):
            out["islands_note"] = f"no component other than the main one has >= {args.island_min_nodes} nodes"
        else:
            island_nodes = np.flatnonzero(np.isin(label, cand))
            n_in = args.islands // 2
            for i in range(args.islands):
                o, d = int(rng.choice(island_nodes)), int(rng.choice(main_nodes))
                if i < n_in:
                    add(d, o, "island_in")
                else:
                    add(o, d, "island_out")
            out["islands"] = {"island_in": n_in, "island_out": args.islands - n_in,
                              "island_nodes": int(len(island_nodes))}
    _write_trips(args.out, rows, rng)
    out["trips"] = len(rows)
    return out


def read_trips(path, limit=None):
    with open(path, newline="") as f:
        rows = list(csv.DictReader(f))
    if limit:
        rows = rows[:limit]
    return [dict(id=int(r["id"]), o=(float(r["origin_lat"]), float(r["origin_lon"])),
                 d=(float(r["destination_lat"]), float(r["destination_lon"])), when=datetime.fromisoformat(r["departure"]),
                 cls=r.get("class", ""), gc_km=float(r.get("gc_km") or 0)) for r in rows]


def signature(keys, cost, distance, duration):
    digest = hashlib.sha256(b"".join(int(k).to_bytes(8, "little") for k in keys)).hexdigest()
    return dict(path=digest, cost=cost, distance=distance, duration=duration)


def quantise(when, keys):
    """Nearest stored time key (same weekday class, minute of day), keys = minutes of day."""
    m = when.hour * 60 + when.minute
    best = min(keys, key=lambda k: (abs(k - m), k))
    return when.replace(hour=best // 60, minute=best % 60, second=0, microsecond=0)


def _percentiles(values, ps=(50, 90, 95, 99)):
    import numpy as np
    if not values:
        return {}
    return {f"p{p}": float(np.percentile(values, p)) for p in ps}


# ---------------------------------------------------------------------------------------------- native
def native(args):
    import numpy as np
    import psutil
    from opennav.tiles import SearchLimitError, SnapError, TileStore
    from opennav.tiles.native import NativeTileRouter

    proc = psutil.Process()
    born = proc.create_time()
    t_ready0 = time.perf_counter()
    store = TileStore(args.pkg)
    router = NativeTileRouter(store, cache_bytes=args.cache_bytes, pages=args.pages, max_states=args.max_states)
    ready_wall = time.time() - born            # process creation -> router ready (includes interpreter + imports)
    load_s = time.perf_counter() - t_ready0
    loaded_rss = proc.memory_info().rss
    items = read_trips(args.trips, args.limit)
    if args.only_class:
        items = [t for t in items if t["cls"] == args.only_class]
    keys = [int(k) for k in args.quantise.split(",")] if args.quantise else None
    prepared, blocks = router.prepared, router.snap_pages
    replay = None
    if args.replay_snaps:
        # route with another run's snaps (edge keys + fractions): isolates routing from snapping (projection R5)
        from opennav.tiles.router import EdgeRef, TileSnap
        replay = {r["id"]: r.get("snaps") for r in json.loads(Path(args.replay_snaps).read_text())["trips"]}
        where = {}
        wanted = {int(k) for snaps in replay.values() if snaps for s in snaps for k, _ in s}
        for t in range(store.n_tiles):
            ek = store.load(t).c["edge_key"]
            for local in np.flatnonzero(np.isin(ek, np.fromiter(wanted, dtype=np.uint64))):
                where[int(ek[local])] = (t, int(local))

        def replayed(snap):
            return TileSnap(lat=0.0, lon=0.0, dist_m=0.0, tie=False, piece_key=0,
                            edges=[(EdgeRef(*where[int(k)], int(k)), float(f)) for k, f in snap])

    def counters():
        io = proc.io_counters()
        # logical reads: whole pages, detail blocks (compact), transit chunks or unpack blocks, snap blocks
        reads = (router.cache.stats.get("misses", 0) + (prepared.reads + getattr(prepared, "detail_reads", 0)
                                                         + prepared.transit_reads if prepared else 0)
                 + (blocks.reads if blocks is not None else 0))
        return (router.cache.stats.get("bytes_read", 0), prepared.bytes_read if prepared else 0,
                prepared.transit_bytes_read if prepared and prepared.transit_entries is not None else 0,
                blocks.bytes_read if blocks is not None else 0, io.read_bytes, io.read_count, reads)

    results = []
    first_query_s = None
    t_all, c_all = time.perf_counter(), time.process_time()
    for trip in items:
        c0, w0, k0 = time.process_time(), time.perf_counter(), counters()
        rec = dict(id=trip["id"], cls=trip["cls"], gc_km=trip["gc_km"])
        try:
            if replay is not None:
                if not replay.get(trip["id"]):
                    raise SnapError("no snaps to replay")
                src, dst = (replayed(x) for x in replay[trip["id"]])
            else:
                src = router.snap(*trip["o"])
                dst = router.snap(*trip["d"])
            rec["snaps"] = [[[int(r.key), float(f)] for r, f in s.edges] for s in (src, dst)]
            rec["tie"] = bool(src.tie or dst.tie)
            when = quantise(trip["when"], keys) if keys else trip["when"]
            route = router.search(src, dst, when)
            rec.update(status="ok", **signature((e.key for e in route.edges), route.cost, route.distance_m,
                                                 route.duration_s),
                       tiles=route.tiles_touched, states=route.states, sweeps=router.last_sweeps,
                       expansions=int(router.last_expansions), edges=len(route.edges))
            if args.keep_keys:
                rec["keys"] = [int(e.key) for e in route.edges]
        except SnapError as e:
            rec.update(status="no_route" if "no route" in str(e) else "snap_error", error=str(e)[:200])
        except SearchLimitError as e:
            rec.update(status="limit", error=str(e)[:200])
        except Exception as e:                          # counted, never dropped
            rec.update(status="error", error=f"{type(e).__name__}: {str(e)[:200]}")
        k1 = counters()
        if getattr(router, "last_kernel_stats", None):
            rec["kernel"] = dict(router.last_kernel_stats)
            router.last_kernel_stats = {}
        rec["cpu_s"] = time.process_time() - c0
        rec["wall_s"] = time.perf_counter() - w0
        rec["raw_bytes"], rec["page_bytes"], rec["transit_bytes"], rec["snap_bytes"], rec["os_read_bytes"], \
            rec["os_reads"], rec["logical_reads"] = (b - a for a, b in zip(k0, k1))
        if first_query_s is None:
            first_query_s = rec["wall_s"]
        results.append(rec)
        if args.progress and len(results) % args.progress == 0:
            ok = sum(r["status"] == "ok" for r in results)
            print(f"{len(results)}/{len(items)} ok={ok} cpu_mean_ms={1000 * sum(r['cpu_s'] for r in results) / len(results):.1f}",
                  file=sys.stderr, flush=True)
    wall, cpu = time.perf_counter() - t_all, time.process_time() - c_all
    info = proc.memory_info()
    summary = summarize(results)
    summary.update(load_s=load_s, ready_since_process_start_s=ready_wall, first_query_s=first_query_s,
                   loaded_rss_mb=loaded_rss / 1e6, peak_wset_mb=getattr(info, "peak_wset", info.rss) / 1e6,
                   wall_s=wall, cpu_s=cpu, cache_bytes=args.cache_bytes, quantise=args.quantise,
                   bounds_loaded=bool(prepared and prepared.bound_bytes), bound_bytes=prepared.bound_bytes if prepared else 0,
                   bound_memory_bytes=getattr(prepared, "bound_memory_bytes", None),
                   bounds_f32=getattr(prepared, "bounds_f32", None),
                   components=bool(getattr(prepared, "components", None) is not None),
                   unreachable_pruned=getattr(router, "unreachable_pruned", None),
                   path_check=router.path_guard.stats() if getattr(router, "path_guard", None) else None,
                   transit_loaded=bool(prepared and prepared.transit_entries is not None),
                   peak_page_bytes=router.peak_page_bytes, tiles=store.n_tiles,
                   edges=store.manifest["totals"]["edges"])
    out = dict(summary=summary, trips=results)
    Path(args.out).write_text(json.dumps(out))
    return summary


def summarize(results):
    import numpy as np
    n = len(results)
    if not n:
        return dict(trips=0)
    status = {}
    for r in results:
        status[r["status"]] = status.get(r["status"], 0) + 1
    cpu = [r["cpu_s"] * 1000 for r in results]
    lat = [r["wall_s"] * 1000 for r in results]
    byts = [r["page_bytes"] + r["transit_bytes"] + r["snap_bytes"] + r["raw_bytes"] for r in results]
    out = dict(trips=n, status=status, cpu_ms_mean=float(np.mean(cpu)), cpu_ms=_percentiles(cpu),
               latency_ms_mean=float(np.mean(lat)), latency_ms=_percentiles(lat),
               logical_bytes_per_trip_mean=float(np.mean(byts)), logical_bytes=_percentiles(byts),
               logical_reads_per_trip_mean=float(np.mean([r.get("logical_reads", 0) for r in results])),
               page_bytes_per_trip_mean=float(np.mean([r["page_bytes"] for r in results])),
               transit_bytes_per_trip_mean=float(np.mean([r["transit_bytes"] for r in results])),
               snap_bytes_per_trip_mean=float(np.mean([r["snap_bytes"] for r in results])),
               os_read_bytes_per_trip_mean=float(np.mean([r["os_read_bytes"] for r in results])),
               logical_mb_per_s=float(sum(byts) / 1e6 / max(1e-9, sum(r["wall_s"] for r in results))),
               os_mb_per_s=float(sum(r["os_read_bytes"] for r in results) / 1e6 /
                                 max(1e-9, sum(r["wall_s"] for r in results))))
    by = {}
    for name, _, _ in CLASSES:
        sub = [r for r in results if r["cls"] == name]
        if sub:
            by[name] = dict(trips=len(sub), ok=sum(r["status"] == "ok" for r in sub),
                            cpu_ms_mean=float(np.mean([r["cpu_s"] * 1000 for r in sub])),
                            latency_ms=_percentiles([r["wall_s"] * 1000 for r in sub]),
                            logical_bytes_mean=float(np.mean([r["page_bytes"] + r["transit_bytes"] + r["snap_bytes"]
                                                              + r["raw_bytes"] for r in sub])),
                            tiles_mean=float(np.mean([r.get("tiles", 0) for r in sub])),
                            gc_km_mean=float(np.mean([r["gc_km"] for r in sub])))
    out["by_class"] = by
    return out


# ---------------------------------------------------------------------------------------------- oracle
def oracle(args):
    import numpy as np
    import psutil
    from opennav.engine.graph import RoadGraph, build_graph
    from opennav.engine.search import Router, Snap, traversed_fractions
    from opennav.tiles import edge_key

    proc = psutil.Process()
    t0 = time.perf_counter()
    if args.graph:
        graph = RoadGraph.load(args.graph)
    else:
        graph = build_graph(Path(args.parquet), log=lambda *a: None)
    router = Router(graph)
    load_s = time.perf_counter() - t0
    keys = np.array([edge_key(graph.seg_ids[graph.seg_idx[i]], graph.piece_idx[i], graph.forward[i])
                     for i in range(graph.n_edges)], dtype=np.uint64)
    lookup = {int(k): i for i, k in enumerate(keys)}
    nat = {r["id"]: r for r in json.loads(Path(args.native).read_text())["trips"]}
    items = [t for t in read_trips(args.trips) if t["id"] in nat]

    def route(src, dst, when):
        (path,) = router.search(src, dst, when, alternatives=0)
        times, turns = router.path_times(path)
        fr = traversed_fractions(len(path.edges), path.start_frac, path.end_frac)
        ks = [int(keys[e]) for e in path.edges]
        sig = signature(ks, path.cost, float((graph.length_m[path.edges] * fr).sum()), float((times + turns).sum()))
        return sig, ks

    out = []
    for t in items:
        n = nat[t["id"]]
        rec = dict(id=t["id"])
        if "keys" in n:
            rec["native_edges_outside_clip"] = sum(int(k) not in lookup for k in n["keys"])
        try:
            src, dst = router.snap(*t["o"]), router.snap(*t["d"])
            rec["snaps"] = [[[int(keys[e]), float(f)] for e, f in s.edges] for s in (src, dst)]
            rec["independent"], _ = route(src, dst, t["when"])
        except Exception as e:
            rec["independent_error"] = f"{type(e).__name__}: {str(e)[:160]}"
        if n.get("snaps"):
            try:
                conv = [Snap(0.0, 0.0, 0.0, [(lookup[k], f) for k, f in s]) for s in n["snaps"]]
                rec["matched"], ks = route(conv[0], conv[1], t["when"])
                if args.keep_keys:
                    rec["keys"] = ks
            except KeyError:
                rec["matched_error"] = "native snap edge not in the clip graph"
            except Exception as e:
                rec["matched_error"] = f"{type(e).__name__}: {str(e)[:160]}"
        out.append(rec)
    info = proc.memory_info()
    res = dict(load_s=load_s, edges=int(graph.n_edges), trips=len(out),
               peak_wset_mb=getattr(info, "peak_wset", info.rss) / 1e6, results=out)
    Path(args.out).write_text(json.dumps(res))
    return {k: v for k, v in res.items() if k != "results"}


# ---------------------------------------------------------------------------------------------- columns (P8)
def columns(args):
    """P8 on stored data: every edge of package A (for example Atlanta alone) looked up by edge key in package
    B (the multi-state package); per column, how many values are bit-identical."""
    import numpy as np
    from opennav.tiles import TileStore

    names = ("urban", "inbound", "dist_core_km", "length_m", "speed_limit_kph", "cls", "flags", "bearing_start",
             "bearing_end", "rev_key", "dst_node_key")

    def gather(store, bbox=None):
        cols = {n: [] for n in ("edge_key",) + names}
        ext = store.extents
        for t in range(store.n_tiles):
            if bbox is not None:
                w, s, e, n = bbox
                if not (ext[t, 1] >= s and ext[t, 0] <= n and ext[t, 3] >= w and ext[t, 2] <= e):
                    continue
            tile = store.load(t)
            for k in cols:
                cols[k].append(np.asarray(tile.c[k]))
        out = {k: np.concatenate(v) for k, v in cols.items()}
        order = np.argsort(out["edge_key"])
        return {k: v[order] for k, v in out.items()}

    a = gather(TileStore(args.a))
    b = gather(TileStore(args.b), args.bbox)
    pos = np.searchsorted(b["edge_key"], a["edge_key"])
    pos = np.minimum(pos, len(b["edge_key"]) - 1)
    found = b["edge_key"][pos] == a["edge_key"]
    rep = dict(a_edges=int(len(a["edge_key"])), found_in_b=int(found.sum()))
    for n in names:
        x, y = a[n][found], b[n][pos[found]]
        same = (x.view(np.uint8).reshape(len(x), -1) == y.view(np.uint8).reshape(len(y), -1)).all(axis=1) \
            if x.dtype == y.dtype else np.zeros(len(x), bool)
        rep[n] = dict(bit_identical=int(same.sum()), differ=int((~same).sum()),
                      max_abs_diff=float(np.max(np.abs(x.astype(np.float64) - y.astype(np.float64)))) if len(x) else 0.0)
    return rep


# ---------------------------------------------------------------------------------------------- compare
def _close(a, b):
    return all(math.isclose(a[k], b[k], rel_tol=1e-9, abs_tol=1e-6) for k in ("cost", "distance", "duration"))


def _same_snaps(a, b):
    """Same candidate edges per endpoint (order-free), fractions within 1e-9."""
    for x, y in zip(a, b):
        if len(x) != len(y):
            return False
        for (kx, fx), (ky, fy) in zip(sorted(x), sorted(y)):
            if kx != ky or abs(fx - fy) > 1e-9:
                return False
    return len(a) == len(b)


def compare(args):
    """Native run (A) against an oracle (B, from `oracle`) or another native run (B)."""
    a = {r["id"]: r for r in json.loads(Path(args.a).read_text())["trips"]}
    braw = json.loads(Path(args.b).read_text())
    b_is_oracle = "results" in braw
    b = {r["id"]: r for r in (braw["results"] if b_is_oracle else braw["trips"])}
    clip_keys = None
    if args.clip_keys:
        clip_keys = set(json.loads(Path(args.clip_keys).read_text()))
    rep = dict(compared=0, identical=0, path_diff=0, numeric_diff=0, a_failed=0, b_failed=0, snap_diff=0,
               snap_diff_with_tie_flag=0, compared_different_snaps=0, path_diff_leaving_clip=0, path_diff_cheaper_in_a=0, eta_rel=[], eta_rel_same_snaps=[], examples=[])
    for i, ra in a.items():
        rb = b.get(i)
        if rb is None:
            continue
        same_snaps = True
        if ra.get("snaps") and rb.get("snaps") and not _same_snaps(ra["snaps"], rb["snaps"]):
            same_snaps = False
            rep["snap_diff"] += 1
            rep["snap_diff_with_tie_flag"] += int(bool(ra.get("tie")))
        if b_is_oracle:
            sb = rb.get("matched")         # the oracle replayed A's snaps
        else:
            sb = rb if rb.get("status") == "ok" else None
            if not same_snaps:
                rep["compared_different_snaps"] += 1
        if ra.get("status") != "ok":
            rep["a_failed"] += 1
            continue
        if sb is None:
            rep["b_failed"] += 1
            continue
        rep["compared"] += 1
        rep["eta_rel"].append(abs(ra["duration"] - sb["duration"]) / max(sb["duration"], 1e-9))
        if same_snaps:
            rep["eta_rel_same_snaps"].append(rep["eta_rel"][-1])
        if ra["path"] == sb["path"] and _close(ra, sb):
            rep["identical"] += 1
        elif ra["path"] == sb["path"]:
            rep["numeric_diff"] += 1
            rep["examples"].append(dict(id=i, kind="numeric", a=ra["duration"], b=sb["duration"]))
        else:
            rep["path_diff"] += 1
            ex = dict(id=i, kind="path", a_cost=ra["cost"], b_cost=sb["cost"], a_eta=ra["duration"],
                      b_eta=sb["duration"], same_snaps=same_snaps)
            if clip_keys is not None and "keys" in ra:
                ex["a_edges_outside_clip"] = sum(int(k) not in clip_keys for k in ra["keys"])
            if b_is_oracle and "native_edges_outside_clip" in rb:
                ex["a_edges_outside_clip"] = rb["native_edges_outside_clip"]
                rep["path_diff_leaving_clip"] += int(rb["native_edges_outside_clip"] > 0)
                rep["path_diff_cheaper_in_a"] += int(ra["cost"] < sb["cost"] - 1e-6)
            rep["examples"].append(ex)
    import numpy as np
    for name in ("eta_rel", "eta_rel_same_snaps"):
        e = rep.pop(name)
        rep[name + "_dev"] = dict(n=len(e), max=float(max(e)) if e else None, exact=int(sum(x == 0 for x in e)),
                                  **({f"p{p}": float(np.percentile(e, p)) for p in (50, 95, 99)} if e else {}))
    rep["examples"] = rep["examples"][:args.examples]
    return rep


# ---------------------------------------------------------------------------------------------- diskread
def diskread(args):
    """Random reads of `block` bytes at 4 KiB-aligned random offsets, one outstanding read (QD1), bypassing the
    OS file cache: FILE_FLAG_NO_BUFFERING on Windows, O_DIRECT on Linux (into a page-aligned buffer), F_NOCACHE
    on macOS. The file should be much larger than the drive's own cache. The result is the `--disk-read-mb-s`
    of `python -m opennav.measure` (G8)."""
    import random
    size = os.path.getsize(args.file)
    rnd = random.Random(args.seed)
    block = args.block
    n = args.n
    if block % 4096 or size < block + 4096:
        raise SystemExit("diskread: --block must be a multiple of 4096 and the file larger than one block")
    if sys.platform != "win32":
        return _diskread_posix(args.file, size, block, n, rnd)
    import ctypes as ct
    from ctypes import wintypes as wt
    k32 = ct.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wt.HANDLE
    k32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ct.c_void_p, wt.DWORD, wt.DWORD, wt.HANDLE]
    k32.ReadFile.argtypes = [wt.HANDLE, ct.c_void_p, wt.DWORD, ct.POINTER(wt.DWORD), ct.c_void_p]
    k32.SetFilePointerEx.argtypes = [wt.HANDLE, ct.c_longlong, ct.POINTER(ct.c_longlong), wt.DWORD]
    GENERIC_READ, SHARE_READ, OPEN_EXISTING = 0x80000000, 1, 3
    NO_BUFFERING = 0x20000000
    h = k32.CreateFileW(str(args.file), GENERIC_READ, SHARE_READ, None, OPEN_EXISTING, NO_BUFFERING, None)
    if h == wt.HANDLE(-1).value:
        raise OSError(ct.get_last_error())
    buf = ct.create_string_buffer(block + 4096)
    addr = (ct.addressof(buf) + 4095) & ~4095
    got = wt.DWORD()
    t0 = time.perf_counter()
    total = 0
    lat = []
    for _ in range(n):
        off = rnd.randrange(0, (size - block) // 4096) * 4096
        a = time.perf_counter()
        k32.SetFilePointerEx(h, off, None, 0)
        if not k32.ReadFile(h, addr, block, ct.byref(got), None):
            raise OSError(ct.get_last_error())
        lat.append(time.perf_counter() - a)
        total += got.value
    wall = time.perf_counter() - t0
    k32.CloseHandle(h)
    return dict(file=str(args.file), file_bytes=size, block=block, reads=n, mb_per_s=total / 1e6 / wall,
                iops=n / wall, latency_ms=_percentiles([x * 1000 for x in lat]))


def _diskread_posix(path, size, block, n, rnd):
    import mmap
    if sys.platform.startswith("linux"):
        flags, how = os.O_RDONLY | os.O_DIRECT, "O_DIRECT"
    else:
        flags, how = os.O_RDONLY, "F_NOCACHE"
    try:
        fd = os.open(path, flags)
    except OSError as e:
        raise SystemExit(f"diskread: cannot open {path} with {how} ({e.strerror}); tmpfs and some overlay "
                         f"filesystems refuse it: use a file on the disk being measured") from e
    try:
        if how == "F_NOCACHE":
            import fcntl
            fcntl.fcntl(fd, getattr(fcntl, "F_NOCACHE", 48), 1)
        buf = mmap.mmap(-1, block)           # page-aligned, as O_DIRECT requires
        total, lat = 0, []
        t0 = time.perf_counter()
        for _ in range(n):
            off = rnd.randrange(0, (size - block) // 4096) * 4096
            a = time.perf_counter()
            got = os.preadv(fd, [buf], off)
            lat.append(time.perf_counter() - a)
            total += got
        wall = time.perf_counter() - t0
    finally:
        os.close(fd)
    return dict(file=str(path), file_bytes=size, block=block, reads=n, cache_bypass=how, mb_per_s=total / 1e6 / wall,
                iops=n / wall, latency_ms=_percentiles([x * 1000 for x in lat]))


# ---------------------------------------------------------------------------------------------- workers
def workers(args):
    """G6 proxy: split the trips over N `native` worker processes and meter the process tree."""
    import subprocess
    import psutil
    from benchmarks.procmon import run as monitor

    items = read_trips(args.trips, args.limit)
    out = Path(args.out)
    parts = []
    with open(args.trips, newline="") as f:
        header, *rows = list(csv.reader(f))
    rows = rows[:len(items)]
    cmds = []
    for w in range(args.workers):
        part = out.with_name(f"{out.stem}.w{w}.csv")
        with open(part, "w", newline="") as f:
            wr = csv.writer(f)
            wr.writerow(header)
            wr.writerows(rows[w::args.workers])
        parts.append(part)
        cmds.append([sys.executable, "-m", "benchmarks.multistate", "native", str(args.pkg), str(args.pages), str(part),
                     str(out.with_name(f"{out.stem}.w{w}.json")), "--cache-bytes", str(args.cache_bytes)])
    # one parent that spawns the workers, so the monitor sees one tree
    launcher = ("import subprocess,sys,json;cmds=json.loads(sys.argv[1]);"
                "ps=[subprocess.Popen(c) for c in cmds];sys.exit(max(p.wait() for p in ps))")
    rep = monitor([sys.executable, "-c", launcher, json.dumps(cmds)], [], 0.1, 1e9, 0.0)
    worker_summaries = [json.loads(out.with_name(f"{out.stem}.w{w}.json").read_text())["summary"]
                        for w in range(args.workers)]
    res = dict(workers=args.workers, cache_bytes=args.cache_bytes, tree=rep, worker_summaries=worker_summaries)
    out.write_text(json.dumps(res, indent=1))
    return dict(peak_tree_rss_mb=rep["peak_tree_rss_mb"], wall_s=rep["wall_s"],
                per_worker_peak_wset_mb=[s["peak_wset_mb"] for s in worker_summaries],
                status=[s["status"] for s in worker_summaries])


# ---------------------------------------------------------------------------------------------- threads
def threads(args):
    """N thread routers in one process (`NativeTileRouter.thread_router`, GIL released in native calls): each
    thread routes an interleaved share of the trips. Reports wall time, process CPU and memory, and checks every
    outcome against a one-thread run of the same trips, bit for bit."""
    import threading
    import psutil
    from opennav.tiles import SearchLimitError, SnapError, TileStore
    from opennav.tiles.native import NativeTileRouter

    proc = psutil.Process()
    items = read_trips(args.trips, args.limit)
    store = TileStore(args.pkg)

    def one(router, trip):
        try:
            r = router.route(trip["o"], trip["d"], trip["when"])
            return signature((e.key for e in r.edges), r.cost, r.distance_m, r.duration_s)
        except (SnapError, SearchLimitError) as e:
            return {"status": type(e).__name__}

    out = {}
    reference = None
    for run, n in enumerate(args.threads, 1):
        # --shared-cache: one page cache of n x --cache-bytes for all threads (WP2.2), else one per thread
        base = NativeTileRouter(store, cache_bytes=args.cache_bytes * (n if args.shared_cache else 1), pages=args.pages)
        routers = [base] + [base.thread_router(shared_cache=args.shared_cache) for _ in range(n - 1)]
        rss_loaded = proc.memory_info().rss
        got = [None] * len(items)
        errors = []

        def body(k):
            try:
                for i in range(k, len(items), n):
                    got[i] = one(routers[k], items[i])
            except BaseException as e:  # noqa: BLE001
                errors.append(repr(e))

        c0, w0 = time.process_time(), time.perf_counter()
        ts = [threading.Thread(target=body, args=(k,)) for k in range(n)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        wall, cpu = time.perf_counter() - w0, time.process_time() - c0
        if reference is None:
            reference = got
        prepared = [r.prepared for r in routers]
        out[f"run{run}_threads_{n}"] = dict(wall_s=round(wall, 2), cpu_s=round(cpu, 2), trips=len(items),
                                   shared_cache=bool(args.shared_cache),
                                   page_bytes_read=sum(p.bytes_read + p.transit_bytes_read for p in prepared),
                                   trips_per_s=round(len(items) / wall, 2), rss_loaded_mb=round(rss_loaded / 1e6, 1),
                                   peak_wset_mb=round(getattr(proc.memory_info(), "peak_wset", 0) / 1e6, 1),
                                   errors=errors, identical_to_first=got == reference)
        del base, routers
    Path(args.out).write_text(json.dumps(out, indent=1))
    return out


# ---------------------------------------------------------------------------------------------- gil
def gil(args):
    """What of a trip runs under the GIL (WP2.2): one router in one thread, every native entry point (tile and
    snap libraries) timed, package-file reads timed, and the Python side profiled. `native_s`: wall time inside
    native calls (ctypes CDLL: the GIL is released); `file_read_s`: inside `BoundedReader.read_at` (os.read
    releases it too); `sha256_s`: inside `hashlib.sha256(data)` (releases it for inputs over 2 KiB); the rest
    of the routing wall time holds the GIL (an upper bound: a few large numpy operations release it too). `top`: Python functions by own time
    (cProfile; its overhead inflates the Python side, so the shares come from the unprofiled pass)."""
    import cProfile
    import pstats
    from opennav.tiles import SearchLimitError, SnapError, TileStore, fileio
    from opennav.tiles.native import NativeTileRouter

    items = read_trips(args.trips, args.limit)
    store = TileStore(args.pkg)
    router = NativeTileRouter(store, cache_bytes=args.cache_bytes, pages=args.pages)
    import hashlib
    spent = {"native": 0.0, "read": 0.0, "sha": 0.0, "native_calls": 0}

    def timed(fn, key):
        def call(*a):
            t = time.perf_counter()
            try:
                return fn(*a)
            finally:
                spent[key] += time.perf_counter() - t
                if key == "native":
                    spent["native_calls"] += 1
        return call
    libs = [router.library] + [getattr(router.snap_pages, "_lib", None)] if router.snap_pages else [router.library]
    for lib in {id(x): x for x in libs if x is not None}.values():
        for name, fn in list(vars(lib).items()):
            if name.startswith("opennav_"):
                setattr(lib, name, timed(fn, "native"))
    fileio.BoundedReader.read_at = timed(fileio.BoundedReader.read_at, "read")
    hashlib.sha256 = timed(hashlib.sha256, "sha")   # looked up at call time by every reader

    def route_all(subset):
        for t in subset:
            try:
                router.route(t["o"], t["d"], t["when"])
            except (SnapError, SearchLimitError):
                pass
    warm = items[:args.warm]
    route_all(warm)
    for k in spent:
        spent[k] = 0
    rest = items[args.warm:]
    w0, c0 = time.perf_counter(), time.thread_time()
    route_all(rest)
    wall, cpu = time.perf_counter() - w0, time.thread_time() - c0
    released = dict(spent)
    held = wall - released["native"] - released["read"] - released["sha"]
    prof = cProfile.Profile()
    prof.enable()
    route_all(rest[:args.profile])
    prof.disable()
    st = pstats.Stats(prof)
    rows = sorted(((v[2], f"{Path(k[0]).name}:{k[1]}:{k[2]}", v[1]) for k, v in st.stats.items()), reverse=True)
    out = dict(trips=len(rest), warm=len(warm), wall_s=round(wall, 3), thread_cpu_s=round(cpu, 3),
               native_s=round(released["native"], 3), native_calls=released["native_calls"],
               file_read_s=round(released["read"], 3), sha256_s=round(released["sha"], 3), gil_held_s=round(held, 3),
               gil_held_share=round(held / wall, 4), gil_held_ms_per_trip=round(held * 1e3 / len(rest), 3),
               amdahl_2_threads=round(1 / (held / wall + (1 - held / wall) / 2), 3),
               top=[dict(fn=name, own_s=round(own, 4), calls=calls) for own, name, calls in rows[:args.top]],
               basis="wall time of one thread on an otherwise idle router; GIL held = wall - native calls - "
                     "file reads - SHA-256 (all timed in the unprofiled pass)")
    Path(args.out).write_text(json.dumps(out, indent=1))
    return {k: v for k, v in out.items() if k != "top"}


def main(argv=None):
    for name in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ.setdefault(name, "1")
    ap = argparse.ArgumentParser(prog="python -m benchmarks.multistate", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="phase", required=True)
    p = sub.add_parser("clip"); p.add_argument("src"); p.add_argument("out"); p.add_argument("--bbox", type=_bbox, required=True)
    for name in ("prepare", "bounds"):
        p = sub.add_parser(name)
        p.add_argument("pkg"); p.add_argument("pages")
        p.add_argument("--bounds-cell", type=float, default=None, required=(name == "bounds"))
        p.add_argument("--fine-bounds", action="store_true")
        p.add_argument("--max-tiles", type=int, default=8192)
        p.add_argument("--max-ghosts", type=int, default=250_000)
        p.add_argument("--max-groups", type=int, default=8192)
        p.add_argument("--max-arcs", type=int, default=500_000)
        p.add_argument("--workers", type=int, default=1)
        if name == "bounds":
            p.add_argument("--major-cell", type=float, default=None,
                           help="own groups for motorway and trunk ghosts on this grid (e.g. 0.001)")
            p.add_argument("--no-traffic", dest="traffic", action="store_false",
                           help="free-flow bound only (no traffic deltas)")
        if name == "prepare":
            p.add_argument("--compact", action="store_true",
                           help="write the compact (v2) sidecar directly: the files prepare + compact write, "
                                "without the v1 pages and transit chunks")
            p.add_argument("--core-format", type=int, choices=(2, 3), default=2,
                           help="with --compact: search core format (3: binary v3 cores, native chunk store only)")
    p = sub.add_parser("compact", help="landmarks for a v1 sidecar, then a compact (v2) copy")
    p.add_argument("--core-format", type=int, choices=(2, 3), default=2,
                   help="search core format (3: binary v3 cores, read by the native chunk store only)")
    p.add_argument("--workers", type=int, default=1, help="processes for the conversion (same bytes as 1)")
    p.add_argument("pkg"); p.add_argument("src"); p.add_argument("dst")
    p.add_argument("--landmarks", type=int, default=8, help="landmark count written to SRC first (0: none)")
    p.add_argument("--no-components", dest="components", action="store_false",
                   help="do not write the weak component table (components.bin) to SRC first")
    p = sub.add_parser("components", help="(re)write the weak component table (components.bin) of a sidecar")
    p.add_argument("pkg"); p.add_argument("pages"); p.add_argument("--workers", type=int, default=1)
    p = sub.add_parser("trips")
    p.add_argument("pkg"); p.add_argument("out")
    p.add_argument("--n", type=int, default=2000)
    p.add_argument("--pool", type=int, default=40_000)
    p.add_argument("--seed", type=int, default=8)
    p.add_argument("--bbox", type=_bbox)
    p.add_argument("--mix", type=lambda s: [float(x) for x in s.split(",")], default=[0.35, 0.35, 0.30],
                   help="shares of local (<25 km), regional (25-150 km), long (>=150 km) trips")
    p.add_argument("--start", default="2026-11-16T00:00:00-05:00", help="Monday 00:00; departures over the week")
    p.add_argument("--minutes", type=int, default=0, help="0: random minute of the week")
    p = sub.add_parser("stress")
    p.add_argument("pkg"); p.add_argument("out")
    p.add_argument("--coast", type=int, default=50, help="coast-to-coast trips")
    p.add_argument("--islands", type=int, default=50, help="island trips (half island_in, half island_out)")
    p.add_argument("--edge-share", type=float, default=0.02, help="westmost/eastmost share of main-component nodes")
    p.add_argument("--coast-min-km", type=float, default=3000.0)
    p.add_argument("--island-min-nodes", type=int, default=5)
    p.add_argument("--seed", type=int, default=8)
    p.add_argument("--start", default="2026-11-16T00:00:00-05:00")
    p = sub.add_parser("native")
    p.add_argument("pkg"); p.add_argument("pages"); p.add_argument("trips"); p.add_argument("out")
    p.add_argument("--cache-bytes", type=int, default=200_000_000)
    p.add_argument("--max-states", type=int, default=20_000_000)
    p.add_argument("--limit", type=int)
    p.add_argument("--only-class")
    p.add_argument("--quantise", help="comma-separated minutes of day: route at the nearest stored time key")
    p.add_argument("--keep-keys", action="store_true")
    p.add_argument("--replay-snaps", help="NATIVE.json of another run: use its snaps (edge keys must exist here)")
    p.add_argument("--progress", type=int, default=0)
    p = sub.add_parser("oracle")
    p.add_argument("trips"); p.add_argument("native"); p.add_argument("out")
    p.add_argument("--parquet"); p.add_argument("--graph")
    p.add_argument("--keep-keys", action="store_true")
    p = sub.add_parser("columns"); p.add_argument("a"); p.add_argument("b"); p.add_argument("--bbox", type=_bbox)
    p = sub.add_parser("compare"); p.add_argument("a"); p.add_argument("b")
    p.add_argument("--clip-keys"); p.add_argument("--examples", type=int, default=20)
    p = sub.add_parser("diskread"); p.add_argument("file")
    p.add_argument("--block", type=int, default=262_144); p.add_argument("--n", type=int, default=2000)
    p.add_argument("--seed", type=int, default=1)
    p = sub.add_parser("threads", help="N thread routers in one process vs one thread (identical outcomes)")
    p.add_argument("pkg"); p.add_argument("pages"); p.add_argument("trips"); p.add_argument("out")
    p.add_argument("--threads", type=int, nargs="+", default=[1, 2]); p.add_argument("--limit", type=int)
    p.add_argument("--cache-bytes", type=int, default=150_000_000)
    p.add_argument("--shared-cache", action="store_true", help="one page cache of N x --cache-bytes (WP2.2)")
    p = sub.add_parser("gil", help="share of one thread's routing time that holds the GIL (WP2.2)")
    p.add_argument("pkg"); p.add_argument("pages"); p.add_argument("trips"); p.add_argument("out")
    p.add_argument("--limit", type=int, default=600); p.add_argument("--warm", type=int, default=100)
    p.add_argument("--profile", type=int, default=200); p.add_argument("--top", type=int, default=25)
    p.add_argument("--cache-bytes", type=int, default=150_000_000)
    p = sub.add_parser("workers")
    p.add_argument("pkg"); p.add_argument("pages"); p.add_argument("trips"); p.add_argument("out")
    p.add_argument("--workers", type=int, default=2); p.add_argument("--cache-bytes", type=int, default=150_000_000)
    p.add_argument("--limit", type=int)
    a = ap.parse_args(argv)
    fn = {"clip": clip, "prepare": prepare, "bounds": prepare, "compact": compact_sidecar, "components": components_sidecar, "trips": trips, "stress": stress, "native": native, "oracle": oracle,
          "compare": compare, "columns": columns, "diskread": diskread, "workers": workers, "threads": threads, "gil": gil}[a.phase]
    res = fn(a)
    print(json.dumps(res, indent=1, default=str))


if __name__ == "__main__":
    main()
