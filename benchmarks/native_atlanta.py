"""Offline native vs oracle CSV benchmark. Run separately per method for meaningful peak RSS."""
from __future__ import annotations

import argparse
import csv
from datetime import datetime, timedelta
import hashlib
import io
import json
import os
import sys
from time import perf_counter, process_time
from types import SimpleNamespace


def corpus(graph, rows, seed, minutes):
    import numpy as np
    from opennav.batch import INPUT_COLUMNS
    from opennav.data.regions import REGIONS

    rng = np.random.default_rng(seed)
    west, south, east, north = REGIONS['atlanta']
    when = datetime.fromisoformat('2026-11-18T08:15:00-05:00')

    def point():
        while True:
            node = rng.integers(graph.n_nodes)
            lat = graph.node_lat[node] + rng.uniform(-0.0002, 0.0002)
            lon = graph.node_lon[node] + rng.uniform(-0.0002, 0.0002)
            if south <= lat <= north and west <= lon <= east:
                return round(lat, 8), round(lon, 8)

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(INPUT_COLUMNS)
    origins = set()
    for index in range(rows):
        origin = point()
        while origin in origins:
            origin = point()
        origins.add(origin)
        destination = point()
        writer.writerow((index, *origin, *destination, (when + timedelta(minutes=index % minutes)).isoformat()))
    return output.getvalue()


def peak(process):
    info = process.memory_info()
    if sys.platform == 'win32':
        return dict(rss=info.rss, peak_rss=info.peak_wset, peak_commit=info.peak_pagefile)
    import resource
    unit = 1 if sys.platform == 'darwin' else 1024
    return dict(rss=info.rss, peak_rss=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * unit)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--method', choices=['alt', 'dijkstra', 'oracle'], default='alt')
    parser.add_argument('--rows', type=int, default=64)
    parser.add_argument('--seed', type=int, default=52)
    parser.add_argument('--minutes', type=int, default=1)
    parser.add_argument('--eager-traffic', action='store_true')
    parser.add_argument('--verify', type=int, default=0, help='check first N rows after timing')
    args = parser.parse_args()
    if min(args.rows, args.minutes) < 1 or not 0 <= args.verify <= args.rows:
        parser.error('require positive rows/minutes and 0 <= verify <= rows')
    import psutil
    process = psutil.Process()
    cpus = process.cpu_affinity()[:2]
    process.cpu_affinity(cpus)
    for name in ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS'):
        os.environ[name] = '1'
    start = perf_counter()
    import numpy as np
    from opennav.batch import run_batch
    from opennav.data.regions import region_for
    from opennav.engine.native import NativeSearch, load_region
    from opennav.engine.summary import route_summary

    imported = perf_counter()
    router = load_region('atlanta')
    loaded = perf_counter()
    oracle = SimpleNamespace(router=router, graph=router.g)
    native = None if args.method == 'oracle' else NativeSearch(
        router, landmarks=args.method == 'alt', lazy_traffic=not args.eager_traffic)
    exported = perf_counter()
    text = corpus(router.g, args.rows, args.seed, args.minutes)
    latencies = []
    samples = []
    output = io.StringIO()

    def select(points):
        assert region_for(points) == 'atlanta'
        return native or oracle

    def measured(engine, *trip):
        begin = perf_counter()
        result = None
        try:
            result = engine.summary(*trip) if native else route_summary(engine, *trip)
        except ValueError as error:
            result = str(error)
            raise
        finally:
            latencies.append(perf_counter() - begin)
            if len(samples) < args.verify:
                samples.append((trip, result))
        return result

    wall = perf_counter()
    cpu = process_time()
    stats = run_batch(io.StringIO(text), lambda: output, measured, select)
    elapsed = perf_counter() - wall
    report = dict(vars(args), **vars(stats), **peak(process), affinity=cpus, edges=router.g.n_edges,
                  arcs=len(router.t_in), imports_s=imported-start, load_s=loaded-imported,
                  export_s=exported-loaded, wall_s=elapsed, cpu_s=process_time()-cpu,
                  valid_per_h=3600*stats.routed/elapsed, cold_valid_per_h=3600*stats.routed/(elapsed+exported-start),
                  p50_p95_p99_ms=(np.percentile(latencies, [50, 95, 99])*1000).tolist(),
                  input_sha256=hashlib.sha256(text.encode()).hexdigest(),
                  output_sha256=hashlib.sha256(output.getvalue().encode()).hexdigest())
    if native:
        report.update({name: getattr(native, name) for name in (
            'snap_s', 'weights_s', 'kernel_s', 'fallback_s', 'fallbacks', 'reweights', 'expansions')})
    print(json.dumps(report, indent=2), flush=True)
    for row in csv.DictReader(io.StringIO(output.getvalue())):
        if row['error'] and not row['error'].startswith(('no route found', 'no drivable road')):
            raise RuntimeError(row['error'])
    for trip, actual in samples:
        try:
            expected = route_summary(oracle, *trip)
        except ValueError as error:
            expected = str(error)
        if actual != expected:
            raise AssertionError((trip, actual, expected))
    if samples:
        print(f'{len(samples)} oracle comparisons including failures: exact match')


if __name__ == '__main__':
    main()
