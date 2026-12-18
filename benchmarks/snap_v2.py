"""WP3 measurements: `snap.bin` v2 (native snapping) against v1 and the oracle. Offline; each phase is a process.

    sidecar  PKG SRC_PAGES DST [--workers N]
             a copy of a prepared sidecar with `snap.bin` rewritten as v2: pages, bounds and transit files are
             hard-linked (never modified), the index re-keyed and re-hashed. Times the v2 snap encoding and
             reports both file sizes.
    encode-time PKG [--every K]
             v1 and v2 snap encoding CPU and bytes on every K-th tile (nothing written)
    p4       ROOT DST OUT.json --tiles 64
             benchmarks/tile_gates.py's P4 points (ROOT/gates/corpus.json) snapped through DST, compared with
             the stored monolithic oracle (ROOT/gates/oracle-*.jsonl) and with the stored v1 native snaps
             (ROOT/gates/native-tNN.json)
    bench    PKG PAGES TRIPS.csv OUT.json [--limit N]
             the two snaps of each trip (benchmarks/multistate.py trips): thread CPU per trip and every snap
             (edge keys, fractions, distance, point, tie flag), so two runs compare bit for bit
    compare  A.json B.json   snaps of two bench runs, bit for bit
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import sys
import time
from pathlib import Path


def _hex(x: float) -> str:
    return float(x).hex()


def snap_record(s):
    return dict(edges=[[int(r.key), _hex(f)] for r, f in s.edges], dist=_hex(s.dist_m), lat=_hex(s.lat),
                lon=_hex(s.lon), tie=bool(s.tie), piece=int(s.piece_key))


# ---------------------------------------------------------------------------------------------------- sidecar
def _encode(task):
    root, owner = task
    from opennav.tiles.snap_pages import snap_page_parts
    from opennav.tiles.store import TileStore
    store = _STORES.get(root) or _STORES.setdefault(root, TileStore(root))
    t0 = time.process_time()
    parts = snap_page_parts(store.load(owner))
    return parts, time.process_time() - t0


_STORES: dict = {}


def sidecar(args):
    from concurrent.futures import ProcessPoolExecutor
    from opennav.tiles.build import manifest_hash
    from opennav.tiles.snap_pages import INDEX_KEY, INDEX_KEY_V1, write_snap_parts
    from opennav.tiles.store import TileStore

    store = TileStore(args.pkg)
    src, dst = Path(args.src), Path(args.dst)
    dst.mkdir(parents=True, exist_ok=False)
    # every sidecar file but the snap blocks, whatever the layout: a compact (v2) sidecar also needs details.bin
    for path in sorted(src.glob('*.bin')):
        if path.name != 'snap.bin':
            os.link(path, dst / path.name)
    index = json.loads((src / 'index.json').read_text())
    index.pop(INDEX_KEY_V1, None)
    index[INDEX_KEY] = []
    wall0, cpu_parts = time.perf_counter(), 0.0
    tasks = [(str(store.root), t) for t in range(store.n_tiles)]
    with (dst / 'snap.bin').open('xb') as stream:
        if args.workers > 1:
            # tiles are written in order; a bounded window of submitted tiles keeps finished tiles that wait
            # for a slower earlier one from piling up in this process (Executor.map submits every tile at once:
            # 10.3 GB on the 11,848-tile national package)
            window = collections.deque()
            with ProcessPoolExecutor(args.workers) as pool:
                for t in range(store.n_tiles + 1):
                    if t < store.n_tiles:
                        window.append(pool.submit(_encode, tasks[t]))
                    while window and (len(window) > 4 * args.workers or t == store.n_tiles):
                        done = len(index[INDEX_KEY])
                        parts, cpu = window.popleft().result()
                        index[INDEX_KEY].append(write_snap_parts(done, *parts, stream))
                        cpu_parts += cpu
                        if args.progress and (done + 1) % args.progress == 0:
                            print(f'{done + 1}/{store.n_tiles}', file=sys.stderr, flush=True)
        else:
            for t in range(store.n_tiles):
                parts, cpu = _encode(tasks[t])
                index[INDEX_KEY].append(write_snap_parts(t, *parts, stream))
                cpu_parts += cpu
    wall = time.perf_counter() - wall0
    index['manifest_hash'] = manifest_hash(index)
    (dst / 'index.json').write_text(json.dumps(index, sort_keys=True))
    rep = dict(tiles=store.n_tiles, edges=store.manifest['totals']['edges'], v2_bytes=(dst / 'snap.bin').stat().st_size,
               v1_bytes=(src / 'snap.bin').stat().st_size if (src / 'snap.bin').exists() else None,
               v2_encode_cpu_s=cpu_parts, v2_wall_s=wall, workers=args.workers)
    print(json.dumps(rep, indent=1))
    Path(args.dst, 'wp3-sidecar.json').write_text(json.dumps(rep, indent=1))
    return rep


def encode_time(args):
    """v1 and v2 snap encoding CPU (and encoded bytes) on every `--every`-th tile, one process, nothing written."""
    from opennav.tiles.snap_pages import snap_page_parts, snap_page_parts_v1
    from opennav.tiles.store import TileStore

    store = TileStore(args.pkg)
    tiles = list(range(0, store.n_tiles, args.every))
    c1 = c2 = b1 = b2 = edges = 0
    for t in tiles:
        tile = store.load(t)
        a = time.process_time()
        v1 = snap_page_parts_v1(tile)
        b = time.process_time()
        v2 = snap_page_parts(tile)
        c = time.process_time()
        c1, c2 = c1 + b - a, c2 + c - b
        b1 += sum(len(d) for d, _ in v1[1])
        b2 += sum(len(d) for d, _ in v2[1])
        edges += tile.n_edges
    rep = dict(tiles=len(tiles), of=store.n_tiles, edges=edges, v1_encode_cpu_s=c1, v2_encode_cpu_s=c2,
               v1_block_bytes=b1, v2_block_bytes=b2)
    print(json.dumps(rep, indent=1))
    return rep


# ---------------------------------------------------------------------------------------------------- p4
def p4(args):
    from benchmarks.tile_gates import CUTS, _oracle_records, same_snap, snap_sig
    from opennav.tiles import SnapError, TileRouter, TileStore
    from opennav.tiles.native import tile_library_path
    from opennav.tiles.snap_pages import INDEX_KEY, SNAP_CACHE_MAX_BYTES, NativeSnapPages

    root, cut = Path(args.root), args.tiles
    gates = root / 'gates'
    doc = json.loads((gates / 'corpus.json').read_text())
    orc = _oracle_records(gates)
    v1 = json.loads((gates / f'native-t{cut}.json').read_text())['snaps']
    # Snapping needs only the package and snap.bin: attach the v2 reader to a TileRouter, so a sidecar whose
    # pages predate a cost-model change (validity key) can still be used for snap parity.
    store = TileStore(root / f't{cut}')
    router = TileRouter(store, cache_bytes=0)
    entries = json.loads((Path(args.pages) / 'index.json').read_text())[INDEX_KEY]
    router.snap_pages = NativeSnapPages(args.pages, entries, store, SNAP_CACHE_MAX_BYTES, tile_library_path())
    rep = dict(cut=cut, pages=str(args.pages), snap_order=router.snap_order is not None)
    cpu = 0.0
    for kind, pts in [('p4', doc['p4_random']), (f'p4n{cut}', doc['p4_near'][str(cut)]['points'])]:
        s = dict(n=0, identical=0, same_no_road=0, tie_flagged=0, differs=0, outcome_differs=0, missing_oracle=0,
                 v1_identical=0, v1_differs=0, v1_tie_differs=0, v1_dist_differs=0, differing=[])
        for i, p in enumerate(pts):
            rid = f'{kind}:{i}'
            c0 = time.thread_time()
            try:
                t = router.snap(*p)
                mine = dict(status='ok', snap=snap_sig(t), tie=bool(t.tie), dist_m=t.dist_m)
            except SnapError:
                mine = dict(status='no-road')
            cpu += time.thread_time() - c0
            s['n'] += 1
            old = v1.get(rid)
            if old == mine or (old and old['status'] == mine['status'] == 'no-road'):
                s['v1_identical'] += 1
            else:
                s['v1_differs'] += 1
                s['v1_tie_differs'] += bool(old and old.get('tie') != mine.get('tie'))
                s['v1_dist_differs'] += bool(old and old.get('dist_m') != mine.get('dist_m'))
            o = orc.get(rid)
            if o is None:
                s['missing_oracle'] += 1
                continue
            if mine['status'] != 'ok' or o['status'] != 'ok':
                s['same_no_road' if mine['status'] == o['status'] else 'outcome_differs'] += 1
                continue
            if same_snap(mine['snap'], o['snap']):
                s['identical'] += 1
            elif mine['tie']:
                s['tie_flagged'] += 1
                s['differing'].append(rid)
            else:
                s['differs'] += 1
                s['differing'].append(rid)
        rep['random' if kind == 'p4' else 'within-10m-of-cut'] = s
    n = sum(rep[k]['n'] for k in ('random', 'within-10m-of-cut'))
    rep.update(points=n, cpu_ms_per_snap=1000 * cpu / n, snap_stats=router.snap_pages.stats())
    Path(args.out).write_text(json.dumps(rep, indent=1))
    print(json.dumps(rep, indent=1))
    return rep


# ---------------------------------------------------------------------------------------------------- bench
def bench(args):
    from benchmarks.multistate import read_trips
    from opennav.tiles import SnapError, TileStore
    from opennav.tiles.native import NativeTileRouter

    store = TileStore(args.pkg)
    router = NativeTileRouter(store, cache_bytes=args.cache_bytes, pages=args.pages)
    trips = read_trips(args.trips, args.limit)
    out, cpu = [], []
    for trip in trips:
        rec = dict(id=trip['id'])
        c0 = time.thread_time()
        snaps = []
        for pt in (trip['o'], trip['d']):
            try:
                snaps.append(snap_record(router.snap(*pt)))
            except SnapError as e:
                snaps.append(dict(error=str(e)))
        cpu.append(time.thread_time() - c0)
        rec['snaps'] = snaps
        out.append(rec)
    import numpy as np
    c = np.array(cpu) * 1000
    blocks = router.snap_pages
    summary = dict(trips=len(trips), native=bool(blocks is not None and blocks.native),
                   snap_cpu_ms_per_trip_mean=float(c.mean()), p50=float(np.percentile(c, 50)),
                   p99=float(np.percentile(c, 99)), total_cpu_s=float(c.sum() / 1000),
                   snap_reads=blocks.reads if blocks else None, snap_bytes_read=blocks.bytes_read if blocks else None,
                   snap_hits=blocks.hits if blocks else None, snap_budget=blocks.budget if blocks else None)
    Path(args.out).write_text(json.dumps(dict(summary=summary, trips=out)))
    print(json.dumps(summary, indent=1))
    return summary


def compare(args):
    a = {r['id']: r['snaps'] for r in json.loads(Path(args.a).read_text())['trips']}
    b = {r['id']: r['snaps'] for r in json.loads(Path(args.b).read_text())['trips']}
    common = sorted(set(a) & set(b))
    diff = [k for k in common if a[k] != b[k]]
    ties = sum(bool(s.get('tie')) for k in common for s in a[k])
    errors = sum('error' in s for k in common for s in a[k])
    rep = dict(trips=len(common), snaps=2 * len(common), differing_trips=len(diff), examples=diff[:10],
               tie_flagged_snaps=ties, error_snaps=errors, only_a=len(set(a) - set(b)), only_b=len(set(b) - set(a)))
    print(json.dumps(rep, indent=1))
    return rep


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('sidecar')
    p.add_argument('pkg'); p.add_argument('src'); p.add_argument('dst')
    p.add_argument('--workers', type=int, default=1)
    p.add_argument('--progress', type=int, default=0)
    p = sub.add_parser('encode-time')
    p.add_argument('pkg'); p.add_argument('--every', type=int, default=1)
    p = sub.add_parser('p4')
    p.add_argument('root'); p.add_argument('pages'); p.add_argument('out')
    p.add_argument('--tiles', type=int, default=64)
    p = sub.add_parser('bench')
    p.add_argument('pkg'); p.add_argument('pages'); p.add_argument('trips'); p.add_argument('out')
    p.add_argument('--limit', type=int)
    p.add_argument('--cache-bytes', type=int, default=200_000_000)
    p = sub.add_parser('compare')
    p.add_argument('a'); p.add_argument('b')
    args = parser.parse_args(argv)
    return dict(sidecar=sidecar, p4=p4, bench=bench, compare=compare, **{'encode-time': encode_time})[args.cmd](args)


if __name__ == '__main__':
    main()
