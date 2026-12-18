"""The lower-bound graph (`bounds.bin`) from a sidecar's transit cores (review 2, WP-B).

The bound graph groups each tile's incoming ghost slots and stores, per group, the cheapest crossing of the tile
into each group of a neighbouring tile (see `native_pages._overlay_tile`). This module builds it from the exact
transit cores instead of the full pages: a core has the same portal-to-portal distances (that is what makes it
exact), in about a tenth of the arcs, and it is in both sidecar formats, so the bounds of a compact (v2) sidecar
can be re-tuned without its v1 pages. A tile without a core falls back to its page.

Two things make the bound tighter, both still lower bounds:

* **Major entrances** (`major_cell_deg`): motorway and trunk ghosts get groups of their own on a finer grid, so a
  local street no longer inherits an Interstate's bound in the same cell (and the reverse).
* **Traffic deltas** (`traffic=True`): for tiles with an affine core, the stored bound is the free-flow
  distance `F(0)` plus the deltas `F(V1) - F(0)` and `F(V2) - F(0)` at the weekday AM and PM peaks. A query at a
  traffic minute adds `l1 * d1 + l2 * d2` (see `TrafficDeltas` in `native/src/bounds.rs` for why that stays a
  lower bound: `F` is concave over the traffic hull and monotone along the traffic cone). Landmarks stay built
  on the free-flow weights, which the traffic weights never undercut.
"""
from __future__ import annotations

import math
from pathlib import Path

import numpy as np

from .fileio import BoundedReader
from .format import decode_tile, encode_tile
from .keys import NONE32, TileIntegrityError, sha256_bytes
from . import compact

#: Ghost classes with groups of their own under `major_cell_deg` (graph.CLASSES: 0 motorway, 1 trunk).
MAJOR_MAX_CLASS = 1


def ghost_groups(tile, cell_deg=None, fine=False, major_cell_deg=None):
    """Local group id of every incoming ghost of `tile`. Without `major_cell_deg` it is the cell grouping of
    before (bit for bit); with it, motorway and trunk ghosts are grouped per class on that finer grid."""
    nodes = tile.c['ghost_dst_node']
    coords = np.column_stack((tile.c['node_lat'][nodes], tile.c['node_lon'][nodes]))
    scale = (1.0 / cell_deg) if cell_deg else (200 if fine else 100)
    cells = np.floor(coords * scale)
    if not major_cell_deg:
        return np.unique(cells, axis=0, return_inverse=True)[1].ravel().astype(np.int32)
    cls = np.asarray(tile.c['ghost_cls'], dtype=np.int64)
    major = cls <= MAJOR_MAX_CLASS
    keys = np.column_stack((cells, np.zeros(len(cells))))
    keys[major, :2] = np.floor(coords[major] * (1.0 / major_cell_deg))
    keys[major, 2] = 1 + cls[major]
    return np.unique(keys, axis=0, return_inverse=True)[1].ravel().astype(np.int32)


def _peak_point(params, hour):
    """(alpha, beta) of a weekday minute, exactly as `QueryPages.peak_scalars` computes it."""
    am = params.am_amplitude * math.exp(-0.5 * ((hour - params.am_peak_hour) / params.peak_width_h) ** 2)
    pm = params.pm_amplitude * math.exp(-0.5 * ((hour - params.pm_peak_hour) / params.peak_width_h) ** 2)
    am = am + params.offpeak_level
    return am + pm, am - pm


def traffic_triangle(params):
    """The two traffic vertices of the delta triangle (the third is the free-flow point): the weekday minutes with
    the largest AM and the largest PM level. None when the model has no traffic to bound (degenerate triangle,
    a vertex outside the traffic cone, or a direction weight outside [0, 1])."""
    if not 0.0 <= params.dir_weight <= 1.0:
        return None
    minutes = [m / 60.0 for m in range(1440)]
    am_w = [params.am_amplitude * math.exp(-0.5 * ((h - params.am_peak_hour) / params.peak_width_h) ** 2)
            for h in minutes]
    pm_w = [params.pm_amplitude * math.exp(-0.5 * ((h - params.pm_peak_hour) / params.peak_width_h) ** 2)
            for h in minutes]
    v1 = _peak_point(params, minutes[int(np.argmax(am_w))])
    v2 = _peak_point(params, minutes[int(np.argmax(pm_w))])
    det = v1[0] * v2[1] - v1[1] * v2[0]
    dw = params.dir_weight
    if not det or any(a - dw * abs(b) < 0 or not math.isfinite(a + b) for a, b in (v1, v2)):
        return None
    return [list(v1), list(v2)]


def _f32_floor(values):
    """Largest float32 not above each (finite, >= 0) value."""
    values = np.asarray(values, dtype=np.float64)
    out = values.astype(np.float32)
    over = out.astype(np.float64) > values
    out[over] = np.nextafter(out[over], np.float32(0))
    return out


def _core_columns(blob, owner):
    # a v3 core (binary, `compact.encode_core_v3`) decodes to the v2 columns, ids widened to u32
    header, cols = compact.decode_core_v3(blob) if blob[:4] == b'ONC3' else decode_tile(blob)
    if header.get('tile_id') != owner or header.get('kind') != 'core':
        raise TileIntegrityError(f'transit core {owner}: unexpected chunk')
    out = dict(core_edges=int(header['core_edges']), ghosts=int(header['ghosts']),
               arc_off=compact.widen_offsets(cols['arc_off']) if cols['arc_off'].dtype != np.int64 else cols['arc_off'],
               arc_out=np.asarray(cols['arc_out']).astype(np.int64),
               dst_tile=np.asarray(cols['dst_tile']).astype(np.int64),
               dst_slot=np.asarray(cols['dst_slot']).astype(np.int64),
               c0=np.asarray(cols['c0'], dtype=np.float64))
    for key in ('dst_tile', 'dst_slot'):  # a narrow (u16) column stores NONE32 as 0xFFFF
        if cols[key].dtype == np.uint16:
            out[key] = np.where(cols[key] == compact.U16_NONE, NONE32, cols[key]).astype(np.int64)
    ca, cb = cols.get('ca'), cols.get('cb')
    if ca is not None and cb is not None and (np.any(ca) or np.any(cb)):
        out['ca'], out['cb'] = np.asarray(ca, dtype=np.float64), np.asarray(cb, dtype=np.float64)
    return out


def _monotone(ca, cb, dir_weight):
    """Every core arc non-decreasing along the traffic cone: |cb| <= dir_weight * ca (so ca >= 0)."""
    return bool(np.all(np.abs(cb) <= dir_weight * ca))


def core_tile_arcs(owner, core, ids, sizes, bases, lookup, triangle, dir_weight, hull):
    """Bound arcs of one tile from its transit core: (values, dst groups, src groups, d1, d2, traffic) with
    `values` the free-flow (or, for a non-monotone traffic core, the all-minute) lower bound and, when `traffic`,
    the deltas at the triangle's two vertices. Groups are global ids."""
    from scipy.sparse import csr_matrix  # scipy only when preparing
    from scipy.sparse.csgraph import dijkstra
    ce, gh = core['core_edges'], core['ghosts']
    empty = (np.zeros(0), np.zeros(0, np.int64), np.zeros(0, np.int64), None, None, False)
    dst_tile, dst_slot = core['dst_tile'], core['dst_slot']
    exits = np.flatnonzero((dst_tile != owner) & (dst_slot != NONE32))
    if not len(exits) or not gh or ids is None or not len(ids):
        return empty
    n = ce + gh
    targets = dst_tile[exits]
    indices = bases[targets] + dst_slot[exits] - sizes[targets, 0].astype(np.int64)
    if np.any(indices < bases[targets]) or np.any(indices >= bases[targets] + sizes[targets, 1]):
        raise TileIntegrityError(f'transit core {owner}: an exit does not arrive at a ghost slot')
    destinations, inverse = np.unique(lookup[indices], return_inverse=True)

    def graph(weights):
        return csr_matrix((weights, core['arc_out'], core['arc_off']), shape=(n, n))

    affine = 'ca' in core
    traffic = affine and triangle is not None and _monotone(core['ca'], core['cb'], dir_weight)
    if traffic:
        points = [(0.0, 0.0)] + [tuple(v) for v in triangle]
    elif affine:  # concave over the hull: its minimum over the hull is at a hull vertex
        points = [tuple(p) for p in hull]
    else:
        points = [(0.0, 0.0)]
    graphs = [graph(core['c0'] if (a, b) == (0.0, 0.0) or not affine else core['c0'] + a * core['ca'] + b * core['cb'])
              for a, b in points]
    vals, rows, cols, d1s, d2s = [], [], [], [], []
    for group in np.unique(ids):
        sources = np.flatnonzero(ids == group) + ce
        per_point = []
        for g in graphs:
            dist = dijkstra(g, indices=sources, min_only=True)[exits]
            best = np.full(len(destinations), np.inf)
            np.minimum.at(best, inverse, dist)
            per_point.append(best)
        base = per_point[0] if traffic else np.min(per_point, axis=0)
        ok = np.isfinite(base)
        vals.append(base[ok])
        rows.append(destinations[ok].astype(np.int64))
        cols.append(np.full(int(ok.sum()), group, dtype=np.int64))
        if traffic:
            for k, out in ((1, d1s), (2, d2s)):
                d = per_point[k][ok] - base[ok]
                out.append(np.where(np.isfinite(d) & (d > 0), d, 0.0))
    cat = np.concatenate
    if traffic:
        return cat(vals), cat(rows), cat(cols), cat(d1s), cat(d2s), True
    return cat(vals), cat(rows), cat(cols), None, None, False


_WORKER = {}


def _init(directory, sizes, bases, lookup, triangle, dir_weight, hull, params, compact_format, transit_key):
    _WORKER.update(directory=Path(directory), sizes=sizes, bases=bases, lookup=lookup, triangle=triangle,
                   dir_weight=dir_weight, hull=hull, params=params, compact=compact_format, transit_key=transit_key)


def _tile_task(task):
    owner, core_entry, page_entry, ids = task
    w = _WORKER
    if ids is None or not len(ids):
        return (np.zeros(0), np.zeros(0, np.int64), np.zeros(0, np.int64), None, None, False), 'none', 0
    if core_entry is not None:
        offset, size, digest = core_entry
        with BoundedReader(w['directory'] / 'transit.bin') as stream:
            stream.seek(offset)
            blob = stream.read(size)
        if len(blob) != size or sha256_bytes(blob) != digest:
            raise TileIntegrityError(f'transit core {owner}: SHA-256 does not match the index')
        core = _core_columns(blob, owner)
        parts = core_tile_arcs(owner, core, ids, w['sizes'], w['bases'], w['lookup'], w['triangle'],
                               w['dir_weight'], w['hull'])
        return parts, 'core', size
    from .native_pages import _overlay_tile, _page_columns
    columns = _page_columns(w['directory'], owner, page_entry, w['compact'])
    out = _overlay_tile(columns, owner, ids, w['sizes'], w['bases'], w['lookup'], w['params'])
    cat = np.concatenate
    parts = (cat([v for v, _, _ in out]), cat([r for _, r, _ in out]), cat([c for _, _, c in out]), None, None, False)
    return parts, 'page', page_entry[1]


def bounds_blob(store, groups, directory, params, index, *, traffic=True, limits=None, workers=1, log=None,
                stats=None):
    """`bounds.bin` bytes for the per-tile local group ids `groups` (shifted to global ids in place), or None
    when above the limits (`stats['bounds_skipped']` says why). Deterministic: workers only change who computes."""
    from .native_pages import BOUND_LIMITS, _ordered, _pool, _traffic_hull
    stats = {} if stats is None else stats
    limits = {**BOUND_LIMITS, **(limits or {})}
    sizes = np.array([(tile['edges'], tile['ghosts']) for tile in store.tiles], dtype=np.uint32)
    bases = np.cumsum(sizes[:, 1], dtype=np.int64) - sizes[:, 1]
    owners = []
    for owner, ids in enumerate(groups):
        count = int(ids.max(initial=-1)) + 1
        ids += len(owners)
        owners.extend([owner] * count)
    stats['bound_groups'] = len(owners)
    if not owners or len(owners) > limits['max_groups']:
        stats['bounds_skipped'] = f'{len(owners)} groups > max_groups {limits["max_groups"]}'
        return None
    lookup = np.concatenate(groups).astype(np.int32) if groups else np.zeros(0, np.int32)
    compact_format = index.get('format') in (compact.FORMAT_V2, compact.FORMAT_V3)
    transit_key = compact.TRANSIT_KEYS[3 if index.get('format') == compact.FORMAT_V3 else 2 if compact_format else 1]
    transit = index.get(transit_key)
    triangle = traffic_triangle(params) if traffic else None
    hull = [tuple(map(float, p)) for p in _traffic_hull(params)]
    init = (str(directory), sizes, bases, lookup, triangle, float(params.dir_weight), hull, params,
            compact_format, transit_key)
    tasks = ((owner, transit[owner][0] if transit is not None and transit[owner] is not None else None,
              index['pages'][owner], groups[owner]) for owner in range(store.n_tiles))
    if workers > 1:
        pool = _pool(workers, _init, init)
        results = _ordered(pool, _tile_task, tasks, workers)
    else:
        pool = None
        _init(*init)
        results = map(_tile_task, tasks)
    values, rows, cols, d1s, d2s, flagged = [], [], [], [], [], np.zeros(len(owners), dtype=np.uint8)
    n_arcs = 0
    stats.update(bound_core_tiles=0, bound_page_tiles=0, bound_traffic_tiles=0, bound_bytes_read=0)
    try:
        for owner, (parts, source, nbytes) in enumerate(results):
            v, r, c, d1, d2, has = parts
            stats['bound_bytes_read'] += nbytes
            if source != 'none':
                stats[f'bound_{source}_tiles'] += 1
            if has:
                nonzero = (d1 > 0) | (d2 > 0)
                if np.any(nonzero):
                    stats['bound_traffic_tiles'] += 1
                    hot = np.unique(c[nonzero])
                    flagged[hot] = 1
            values.append(v)
            rows.append(r)
            cols.append(c)
            d1s.append(d1 if has else np.zeros(len(v)))
            d2s.append(d2 if has else np.zeros(len(v)))
            n_arcs += len(v)
            if n_arcs > limits['max_arcs']:
                stats['bounds_skipped'] = f'more than max_arcs {limits["max_arcs"]} group arcs'
                return None
            if log and (owner + 1) % 500 == 0:
                log(f'bounds: {owner + 1}/{store.n_tiles} tiles, {n_arcs} arcs')
    finally:
        if pool is not None:
            pool.shutdown(cancel_futures=True)
    stats['bound_arcs'] = n_arcs
    cat = (lambda parts, dtype: np.concatenate(parts).astype(dtype) if parts else np.zeros(0, dtype))
    values, rows, cols = cat(values, np.float64), cat(rows, np.int64), cat(cols, np.int64)
    order = np.lexsort((cols, rows))  # reverse CSR: rows are destination groups, columns are source groups
    data, indices = values[order], cols[order].astype(np.int32)
    indptr = np.zeros(len(owners) + 1, dtype=np.int64)
    np.cumsum(np.bincount(rows, minlength=len(owners)), out=indptr[1:])
    columns = dict(owners=np.array(owners, dtype=np.int32), lookup=lookup, sizes=sizes, data=data,
                   indices=indices, indptr=indptr.astype(np.int32))
    header = {}
    keep = flagged[cols[order]] == 1
    if triangle is not None and np.any(flagged):
        d1, d2 = cat(d1s, np.float64), cat(d2s, np.float64)
        columns.update(group_traffic=flagged, d1=_f32_floor(d1[order][keep]), d2=_f32_floor(d2[order][keep]))
        header['traffic'] = dict(v=triangle, dir_weight=float(params.dir_weight), arcs=int(keep.sum()))
        stats['bound_traffic_arcs'] = int(keep.sum())
    else:
        stats['bound_traffic_arcs'] = 0
    return encode_tile(header, columns)


def attach_traffic(library, handle, header, columns, n_groups):
    """Give a native bound graph its traffic deltas when `bounds.bin` has them and the library can use them.
    Returns whether it did (else the graph keeps the free-flow weights, a valid bound at every minute)."""
    info = header.get('traffic') if isinstance(header, dict) else None
    if not info or not hasattr(library, 'opennav_tiles_bounds_graph_set_traffic_v1'):
        return False
    flags, d1, d2 = columns.get('group_traffic'), columns.get('d1'), columns.get('d2')
    try:
        (a1, b1), (a2, b2) = info['v']
        dir_weight = float(info['dir_weight'])
    except (KeyError, TypeError, ValueError) as error:
        raise TileIntegrityError('invalid bound traffic header') from error
    if (flags is None or d1 is None or d2 is None or flags.dtype != np.uint8 or flags.shape != (n_groups,)
            or d1.shape != d2.shape or d1.ndim != 1 or len(d1) != info.get('arcs')):
        raise TileIntegrityError('invalid bound traffic columns')
    flags = np.ascontiguousarray(flags)
    d1 = np.ascontiguousarray(d1, dtype=np.float64)
    d2 = np.ascontiguousarray(d2, dtype=np.float64)
    rc = library.opennav_tiles_bounds_graph_set_traffic_v1(
        handle, float(a1), float(b1), float(a2), float(b2), dir_weight, flags.ctypes.data if n_groups else 0,
        n_groups, d1.ctypes.data if len(d1) else 0, d2.ctypes.data if len(d2) else 0, len(d1))
    if rc != 0:
        raise TileIntegrityError('invalid bound traffic deltas')
    return True


def prepare_bounds(store, directory, params, index, *, cell_deg, major_cell_deg=None, traffic=True, limits=None,
                   workers=1, log=None, stats=None):
    """Group every tile's ghosts (reads the package tiles) and build `bounds.bin` from the sidecar at
    `directory` (`index`: its parsed index). Returns the blob or None (see `bounds_blob`)."""
    from .native_pages import _ordered, _pool
    stats = {} if stats is None else stats
    if workers > 1:
        pool = _pool(workers)
        try:
            groups = list(_ordered(pool, _groups_task, ((str(store.root), owner, cell_deg, major_cell_deg)
                                                        for owner in range(store.n_tiles)), workers))
        finally:
            pool.shutdown(cancel_futures=True)
    else:
        groups = [ghost_groups(store.load(owner), cell_deg=cell_deg, major_cell_deg=major_cell_deg)
                  for owner in range(store.n_tiles)]
    if log:
        log(f'bounds: grouped {store.n_tiles} tiles')
    return bounds_blob(store, groups, directory, params, index, traffic=traffic, limits=limits, workers=workers,
                       log=log, stats=stats)


def _groups_task(task):
    from .native_pages import _worker_store
    root, owner, cell_deg, major_cell_deg = task
    return ghost_groups(_worker_store(root).load(owner), cell_deg=cell_deg, major_cell_deg=major_cell_deg)


def describe(blob):
    """A short JSON-able summary of a `bounds.bin` (groups, arcs, traffic)."""
    header, columns = decode_tile(blob)
    return dict(groups=len(columns['owners']), arcs=len(columns['data']), traffic=header.get('traffic'),
                bytes=len(blob))


__all__ = ['ghost_groups', 'traffic_triangle', 'core_tile_arcs', 'bounds_blob', 'attach_traffic',
           'prepare_bounds', 'MAJOR_MAX_CLASS']
