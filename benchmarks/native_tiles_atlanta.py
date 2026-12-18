"""Offline Atlanta tile benchmark: run build, oracle and native in separate processes."""
from __future__ import annotations

import argparse
import csv
from datetime import datetime
from functools import wraps
import hashlib
import json
import math
import os
from pathlib import Path
from time import perf_counter, process_time

from .native_atlanta import corpus, peak


def profile_native(router):
    """Disjoint wall times for this single-worker benchmark (exclude nested phases)."""
    from opennav.tiles.tile import LoadedTile

    seconds = {}
    stack = []

    def time_call(obj, name, key):
        original = getattr(obj, name)

        @wraps(original)
        def timed(*args, **kwargs):
            stack.append(0.0)
            begin = perf_counter()
            try:
                return original(*args, **kwargs)
            finally:
                elapsed = perf_counter() - begin
                seconds[key] = seconds.get(key, 0.0) + elapsed - stack.pop()
                if stack:
                    stack[-1] += elapsed

        setattr(obj, name, timed)

    for method in ('snap', '_endpoints', '_unpack', '_unpack_v2', '_run', '_run_v2', 'search'):
        if hasattr(router, method):
            time_call(router, method, method.strip('_'))
    time_call(router.store, 'load', 'raw_load')
    if router.prepared:
        for method in ('load', 'reweight', 'bounds', 'load_core', 'load_unpack'):
            if hasattr(router.prepared, method):
                time_call(router.prepared, method, 'page_' + method)
    time_call(LoadedTile, 'derive', 'derive')
    time_call(router.library, 'opennav_tiles_step_v1', 'rust_sweep')
    for fn, label in (
        ('opennav_tiles_v2_add_goal_v1', 'rust_goal'),
        ('opennav_tiles_v2_solve_bounds_v1', 'rust_bounds'),
        ('opennav_tiles_v2_add_start_v1', 'rust_start'),
        ('opennav_tiles_v2_step_core_v1', 'rust_core_sweep'),
        ('opennav_tiles_v2_step_full_v1', 'rust_full_sweep'),
    ):
        if hasattr(router.library, fn):
            time_call(router.library, fn, label)
    return seconds


def build(args):
    from opennav.engine.graph import RoadGraph
    from opennav.engine.native import region_dir
    from opennav.tiles import build_tiles
    from opennav.tiles.snap import write_snap_order

    args.root.mkdir(parents=True, exist_ok=False)
    start = perf_counter()
    graph = RoadGraph.load(args.graph or region_dir('atlanta') / 'graph.pkl')
    loaded = perf_counter()
    manifest = build_tiles(graph, args.root, tile_target_edges=args.tile_edges, log=lambda *_: None)
    order = write_snap_order(graph, args.root)
    built = perf_counter()
    text = corpus(graph, args.rows, args.seed, args.minutes)
    (args.root / 'trips.csv').write_bytes(text.encode())
    return dict(graph_s=loaded-start, build_s=built-loaded, corpus_s=perf_counter()-built,
                snap_order_bytes=sum(tile['bytes'] for tile in order['tiles']),
                package_bytes=sum(tile['bytes'] for tile in manifest['tiles']), **manifest['totals'])


def signature(keys, cost, distance, duration):
    digest = hashlib.sha256(b''.join(int(key).to_bytes(8, 'little') for key in keys)).hexdigest()
    return dict(path=digest, cost=cost, distance=distance, duration=duration)


def prepare(args, process):
    start = perf_counter()
    from opennav.tiles import TileStore
    from opennav.tiles.native_pages import prepare_pages

    store = TileStore(args.root)
    loaded = perf_counter()
    loaded_rss = process.memory_info().rss
    cpu = process_time()
    stats = prepare_pages(store, args.pages, fine_bounds=args.fine_bounds, snap_index=args.snap_index,
                          transit_core=args.transit_core, library=args.library, compact_pages=args.compact,
                          workers=args.workers)
    return dict(load_s=loaded-start, loaded_rss=loaded_rss, prepare_s=perf_counter()-loaded,
                cpu_s=process_time()-cpu, reads=store.n_tiles, bytes_read=sum(t['bytes'] for t in store.tiles),
                sidecar_bytes=sum(file.stat().st_size for file in args.pages.iterdir()), **stats, **peak(process))


def convert(args):
    """v1 sidecar (--pages) -> compact v2 sidecar (--out) with `convert_sidecar(..., workers=--workers)`."""
    from opennav.tiles import TileStore
    from opennav.tiles.compact import convert_sidecar

    start = perf_counter()
    stats = convert_sidecar(TileStore(args.root), args.pages, args.out, workers=args.workers)
    return dict(convert_s=perf_counter() - start, workers=args.workers, **stats)


def oracle_route(router, source, target, departure):
    from opennav.engine.search import traversed_fractions
    from opennav.tiles import edge_key

    graph = router.g
    (path,) = router.search(source, target, departure, alternatives=0)
    times, turns = router.path_times(path)
    fractions = traversed_fractions(len(path.edges), path.start_frac, path.end_frac)
    keys = (edge_key(graph.seg_ids[graph.seg_idx[edge]], graph.piece_idx[edge], graph.forward[edge])
            for edge in path.edges)
    return signature(keys, path.cost, (graph.length_m[path.edges] * fractions).sum(), (times + turns).sum())


def snap_signature(snap, graph=None):
    from opennav.tiles import edge_key

    def key(ref):
        if graph is None:
            return int(ref.key)
        return int(edge_key(graph.seg_ids[graph.seg_idx[ref]], graph.piece_idx[ref], graph.forward[ref]))

    return [snap.lat, snap.lon, snap.dist_m, [[key(ref), float(fraction)] for ref, fraction in snap.edges]]


def matched_oracle(router, root, trips):
    """Replay tile snaps on the monolith outside the timed run, without changing the trip corpus."""
    from opennav.engine.search import Snap
    from opennav.tiles import TileRouter, TileStore, edge_key

    tiled = TileRouter(TileStore(root), cache_bytes=12_000_000)
    snaps = [(tiled.snap(*origin), tiled.snap(*destination), when) for origin, destination, when in trips]
    wanted = {ref.key for origin, destination, _ in snaps for snap in (origin, destination) for ref, _ in snap.edges}
    graph = router.g
    lookup = {}
    for index in range(graph.n_edges):
        key = edge_key(graph.seg_ids[graph.seg_idx[index]], graph.piece_idx[index], graph.forward[index])
        if key in wanted:
            lookup[key] = index

    def convert(snap):
        return Snap(snap.lat, snap.lon, snap.dist_m, [(lookup[ref.key], frac) for ref, frac in snap.edges])

    results = [oracle_route(router, convert(origin), convert(destination), when) for origin, destination, when in snaps]
    return results, [[snap_signature(origin), snap_signature(destination)] for origin, destination, _ in snaps]


def run(args, process):
    import numpy as np

    native = args.phase == 'native'
    expected = args.root / ('oracle-snaps.json' if args.snap_only else 'oracle.json')
    source = args.root / 'trips.csv'
    input_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    with source.open(newline='') as stream:
        trips = [(tuple(map(float, row[1:3])), tuple(map(float, row[3:5])), datetime.fromisoformat(row[5]))
                 for row in list(csv.reader(stream))[1:]]
    if args.limit:
        trips = trips[:args.limit]
    before = perf_counter()
    if native:
        from opennav.tiles import TileStore
        from opennav.tiles.native import NativeTileRouter
        from opennav.tiles.snap import SnapOrder
        router = NativeTileRouter(TileStore(args.root), cache_bytes=args.cache_bytes, library=args.library,
                                  pages=args.pages)
        if SnapOrder.exists(router.store) != (router.snap_order is not None):
            raise RuntimeError('snap-order sidecar not loaded')
    else:
        from opennav.engine.graph import RoadGraph
        from opennav.engine.native import region_dir
        from opennav.engine.search import Router
        router = Router(RoadGraph.load(args.graph or region_dir('atlanta') / 'graph.pkl'))
    load_s = perf_counter() - before
    loaded_rss = process.memory_info().rss
    phases = profile_native(router) if native and args.profile else None
    results, latencies, snaps = [], [], []
    sweeps = states = expansions = touched = ties = 0
    snap_s = snap_cpu_s = 0.0
    def endpoint(point):
        try:
            return router.snap(*point)
        except ValueError as error:
            from opennav.tiles import SnapError
            if not args.snap_only or not (isinstance(error, SnapError) if native else
                                          str(error).startswith('no drivable road near ')):
                raise
            return None

    start, cpu = perf_counter(), process_time()
    for origin, destination, departure in trips:
        begin = perf_counter()
        snap_cpu = process_time()
        src, dst = endpoint(origin), endpoint(destination)
        snap_cpu_s += process_time() - snap_cpu
        snap_s += perf_counter() - begin
        snaps.append([None if snap is None else snap_signature(snap, None if native else router.g)
                      for snap in (src, dst)])
        if native:
            ties += int(any(snap.tie for snap in (src, dst) if snap is not None))
        if args.snap_only:
            latencies.append(perf_counter() - begin)
            continue
        if native:
            route = router.search(src, dst, departure)
            results.append(signature((edge.key for edge in route.edges), route.cost,
                                     route.distance_m, route.duration_s))
            sweeps += router.last_sweeps
            states += route.states
            expansions += router.last_expansions
            touched += route.tiles_touched
        else:
            results.append(oracle_route(router, src, dst, departure))
        latencies.append(perf_counter() - begin)
    elapsed = perf_counter() - start
    report = dict(load_s=load_s, loaded_rss=loaded_rss, rows=len(trips), wall_s=elapsed, cpu_s=process_time()-cpu,
                  input_sha256=input_hash, snap_s=snap_s, endpoints=2*len(trips),
                  snap_failures=sum(snap is None for pair in snaps for snap in pair),
                  p50_p95_ms=(np.percentile(latencies, [50, 95])*1000).tolist(), **peak(process))
    if args.snap_only:
        report.update(endpoints_per_second=2*len(trips)/elapsed)
    else:
        report.update(routes_per_hour=3600*len(trips)/elapsed)
    if not native:
        matched, replay = ([], []) if args.snap_only else matched_oracle(router, args.root, trips)
        expected.write_text(json.dumps(dict(input_sha256=input_hash, results=results, matched=matched,
                                            snaps=replay, independent=snaps)))
        return report
    report.update(cache_bytes=args.cache_bytes, resident_raw_cache=router.cache.bytes, **router.cache.stats,
                  snap_order_loaded=router.snap_order is not None,
                  snap_order_resident=router.snap_order.bytes if router.snap_order is not None else 0,
                  phases_s=phases, non_snap_s=elapsed-snap_s,
                  snap_cpu_s=snap_cpu_s, non_snap_cpu_s=report['cpu_s']-snap_cpu_s,
                  page_reads=router.prepared.reads if router.prepared else 0,
                  decoded_bytes=router.prepared.resident if router.prepared else 0,
                  decoded_hits=router.prepared.hits if router.prepared else 0,
                  decoded_evictions=router.prepared.evictions if router.prepared else 0,
                  page_bytes_read=router.prepared.bytes_read if router.prepared else 0,
                  bound_bytes=router.prepared.bound_bytes if router.prepared else 0,
                  peak_page_bytes=router.peak_page_bytes, page_misses=router.page_misses,
                  tile_sweeps=sweeps, touched=touched, states=states, expansions=expansions, snap_ties=ties)
    if router.prepared and router.prepared.transit_entries is not None:
        report.update(transit_core_loaded=True,
                      transit_reads=router.prepared.transit_reads,
                      transit_bytes_read=router.prepared.transit_bytes_read,
                      transit_hits=router.prepared.transit_hits,
                      transit_evictions=router.prepared.transit_evictions,
                      transit_resident=router.prepared.transit_resident)
    else:
        report.update(transit_core_loaded=False)
    blocks = router.snap_pages
    report.update(snap_index_loaded=blocks is not None)
    if blocks is not None:
        report.update(snap_index_reads=blocks.reads, snap_index_bytes_read=blocks.bytes_read,
                      snap_index_hits=blocks.hits, snap_index_evictions=blocks.evictions,
                      snap_index_resident=blocks.resident)
    if expected.exists():
        oracle = json.loads(expected.read_text())
        if (oracle['input_sha256'] != input_hash or len(oracle['results']) < len(results)
                or len(oracle.get('independent', [])) < len(snaps) or len(oracle.get('matched', [])) < len(results)
                or (not args.snap_only and len(oracle.get('snaps', [])) < len(results))):
            raise ValueError('regenerate oracle results for this corpus')
        report.update(independent_endpoint_mismatches=[
            2*index+side for index, pair in enumerate(snaps) for side in (0, 1)
            if pair[side] != oracle['independent'][index][side]])
        if args.snap_only:
            return report

        def differences(reference):
            return [index for index, (actual, want) in enumerate(zip(results, reference))
                    if actual['path'] != want['path'] or not all(
                        math.isclose(actual[key], want[key], rel_tol=1e-9, abs_tol=1e-6)
                        for key in ('distance', 'duration', 'cost'))]

        report.update(compared=len(results), end_to_end_mismatches=differences(oracle['results']),
                      replay_input_mismatches=[index for index, pair in enumerate(snaps) if pair != oracle['snaps'][index]],
                      matched_snap_mismatches=differences(oracle['matched']))
    elif report['snap_order_loaded'] or args.snap_only:
        raise ValueError('run the corresponding oracle phase for this corpus first')
    return report


def parity_failed(report):
    return bool(report.get('matched_snap_mismatches') or report.get('replay_input_mismatches') or
                (report.get('snap_order_loaded') and
                 (report.get('end_to_end_mismatches') or report.get('independent_endpoint_mismatches'))))


def main():
    import psutil

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=['build', 'oracle', 'prepare', 'convert', 'native'])
    parser.add_argument('root', type=Path)
    parser.add_argument('--rows', type=int, default=8, help='build: number of trips')
    parser.add_argument('--seed', type=int, default=52)
    parser.add_argument('--minutes', type=int, default=1440)
    parser.add_argument('--tile-edges', type=int, default=16_000)
    parser.add_argument('--cache-bytes', type=int, default=24_000_000)
    parser.add_argument('--library', type=Path)
    parser.add_argument('--graph', type=Path, help="build, oracle: the graph.pkl to cut (default: the region's graph.pkl)")
    parser.add_argument('--pages', type=Path, help='new directory for prepare; existing directory for native')
    parser.add_argument('--fine-bounds', action='store_true', help='prepare: use 0.005-degree entrance cells')
    parser.add_argument('--snap-index', action='store_true', help='prepare: include checked spatial snap blocks')
    parser.add_argument('--transit-core', action='store_true', help='prepare: include exact affine transit cores')
    parser.add_argument('--compact', action='store_true',
                        help='prepare: write the compact (v2) sidecar directly (the bytes of prepare + convert_sidecar)')
    parser.add_argument('--workers', type=int, default=1, help='prepare, convert: processes (same bytes as 1)')
    parser.add_argument('--out', type=Path, help='convert: new directory for the compact (v2) sidecar')
    parser.add_argument('--profile', action='store_true', help='native: record exclusive wall times')
    parser.add_argument('--snap-only', action='store_true', help='oracle/native: compare just endpoints, including failures')
    parser.add_argument('--limit', type=int, help='time a prefix of the saved trips')
    args = parser.parse_args()
    if args.phase == 'prepare' and not args.pages:
        parser.error('prepare requires --pages')
    if args.phase == 'convert' and not (args.pages and args.out):
        parser.error('convert requires --pages (v1) and --out')
    if min(args.rows, args.minutes, args.tile_edges, args.limit or 1) <= 0 or args.cache_bytes < 0:
        parser.error('require positive counts and nonnegative cache')
    for name in ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS'):
        os.environ[name] = '1'
    process = psutil.Process()
    if hasattr(process, 'cpu_affinity'):
        process.cpu_affinity(process.cpu_affinity()[:2])
    if args.phase == 'build':
        report = dict(**build(args), **peak(process))
    elif args.phase == 'prepare':
        report = prepare(args, process)
    elif args.phase == 'convert':
        report = dict(**convert(args), **peak(process))
    else:
        report = run(args, process)
    print(json.dumps(dict(phase=args.phase, **report), indent=2))
    if parity_failed(report):
        raise SystemExit(1)


if __name__ == '__main__':
    main()
