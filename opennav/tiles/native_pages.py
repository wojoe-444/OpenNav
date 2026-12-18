"""Offline, profile-bound search pages. One checked tile at a time, no graph load."""
from __future__ import annotations

from collections import OrderedDict
from contextlib import nullcontext
import ctypes as ct
from dataclasses import asdict
import hashlib
import json
import math
from pathlib import Path
from types import SimpleNamespace
import weakref

import numpy as np

from ..engine.profile import CostModel, Params, _vec
from .manifest import manifest_hash
from .fileio import BoundedReader
from .format import decode_tile, encode_tile, layout_columns, tile_layout
from .keys import NONE32, TileIntegrityError, TileMismatchError, sha256_bytes
from .snap_pages import INDEX_KEY as SNAP_INDEX_KEY, snap_page_parts, write_snap_parts
from . import compact


class _CorePage(ct.Structure):
    _fields_ = [('tile', ct.c_uint32), ('orig_edges', ct.c_uint32), ('core_edges', ct.c_uint32),
                ('ghosts', ct.c_uint32), ('core_arcs', ct.c_uint32), ('offsets', ct.c_void_p),
                ('outgoing', ct.c_void_p), ('c0', ct.c_void_p), ('ca', ct.c_void_p), ('cb', ct.c_void_p),
                ('heads', ct.c_void_p), ('slots_at_head', ct.c_void_p)]


class _UnpackChunk(ct.Structure):
    """Column pointers of a decoded unpack chunk for `opennav_tiles_unpack_run_v1`."""
    _fields_ = [('width', ct.c_uint32), ('n_roots', ct.c_uint32), ('n_tree', ct.c_uint32), ('n_leaf', ct.c_uint32),
                ('n_tedges', ct.c_uint32), ('n_eta', ct.c_uint32),
                ('root_tree', ct.c_void_p), ('tree_left', ct.c_void_p), ('tree_right', ct.c_void_p),
                ('leaf_edge', ct.c_void_p), ('leaf_eta_id', ct.c_void_p), ('eta', ct.c_void_p),
                ('t_local', ct.c_void_p), ('t_key', ct.c_void_p), ('t_length', ct.c_void_p),
                ('t_free', ct.c_void_p), ('t_u', ct.c_void_p), ('t_krad', ct.c_void_p)]


def _buffer_address(data):
    """Address of the first byte of `data` (bytes), which the caller keeps alive while the address is used."""
    return np.frombuffer(data, dtype=np.uint8).ctypes.data if len(data) else 0


def _column_address(base, layout, name, dtype, count=None):
    """Address of a 1-D, aligned column of `dtype` (with `count` items, if given) in a chunk `layout`, or None."""
    dt, shape, offset, n = layout[name]
    if dt != dtype or len(shape) != 1 or (count is not None and n != count) or (base + offset) % dt.alignment:
        return None
    return base + offset if n else 0


class _UnpackColumns:
    """The columns of an unpack chunk. `native` is its `_UnpackChunk` (None if the layout is not the expected
    one; the Python unpacking path then serves it). Arrays are built only when a column is indexed."""
    __slots__ = ('native', '_data', '_layout', '_columns')

    _WANTED = dict(leaf_eta_id=np.uint16, eta=np.float64, t_local=np.uint32, t_key=np.uint64,
                   t_length=np.float64, t_free=np.float64, t_u=np.float64, t_krad=np.float64)

    def __init__(self, data, layout):
        self._data = data
        self._layout = layout
        self._columns = None
        self.native = None
        try:
            names = ('root_tree', 'tree_left', 'tree_right', 'leaf_edge')
            width = layout['root_tree'][0].itemsize
            if width not in (2, 4):
                return
            base = _buffer_address(data)
            n = {k: layout[k][3] for k in (*names, *self._WANTED)}
            tree = [_column_address(base, layout, k, np.dtype(f'<u{width}')) for k in names]
            rest = [_column_address(base, layout, k, np.dtype(v)) for k, v in self._WANTED.items()]
            n_tedges = n['t_local']
            if (any(x is None for x in (*tree, *rest))
                    or n['leaf_eta_id'] != n['leaf_edge'] or n['tree_left'] != n['tree_right']
                    or any(n[k] != n_tedges for k in ('t_key', 't_length', 't_free', 't_u', 't_krad'))):
                return
            self.native = _UnpackChunk(width, n['root_tree'], n['tree_left'], n['leaf_edge'], n_tedges, n['eta'],
                                       *tree, *rest)
        except (KeyError, AttributeError, TypeError):
            self.native = None

    def __getitem__(self, name):
        if self._columns is None:
            self._columns = layout_columns(self._data, self._layout)
        return self._columns[name]


class _TransitBuildView(ct.Structure):
    _fields_ = [('ok', ct.c_int32), ('core_edges', ct.c_uint32), ('ghosts', ct.c_uint32),
                ('core_arcs', ct.c_size_t), ('n_tree', ct.c_size_t), ('n_leaf', ct.c_size_t),
                ('n_tedges', ct.c_size_t), ('arc_off', ct.c_void_p), ('arc_out', ct.c_void_p),
                ('c0', ct.c_void_p), ('ca', ct.c_void_p), ('cb', ct.c_void_p), ('dst_tile', ct.c_void_p),
                ('dst_slot', ct.c_void_p), ('orig_local', ct.c_void_p), ('root_tree', ct.c_void_p),
                ('tree_left', ct.c_void_p), ('tree_right', ct.c_void_p), ('leaf_edge', ct.c_void_p),
                ('leaf_eta_id', ct.c_void_p), ('t_local', ct.c_void_p)]


def _copy_view(ptr, count, dtype):
    if not count:
        return np.zeros(0, dtype=dtype)
    ctype = np.ctypeslib.as_ctypes_type(dtype)
    return np.ctypeslib.as_array(ct.cast(ptr, ct.POINTER(ctype)), shape=(count,)).copy()


# Default bound-graph limits, sized for small (metro) packages. A larger package skips the bound graph
# unless prepare_pages() is given a coarser `bounds_cell_deg` and higher limits (see native/tiles.md).
BOUND_LIMITS = dict(max_tiles=8192, max_ghosts=250_000, max_groups=8192, max_arcs=500_000)

# Landmarks (ALT) per bound graph: the query settles the bound graph goal-directed (A*), with the same exact
# distances. 8 cost 8 x 2 x 4 bytes per group; 16 settled ~10 % fewer groups on the multi-state package.
LANDMARKS = 8


def _bounds_graph(library, columns, n_tiles):
    """A Rust `BoundsGraph` handle for decoded `bounds.bin` columns (the caller frees it)."""
    handle = ct.c_void_p()
    indptr = np.ascontiguousarray(columns['indptr'], dtype=np.int32)
    indices = np.ascontiguousarray(columns['indices'], dtype=np.int32)
    bdata = np.ascontiguousarray(columns['data'], dtype=np.float64)
    lookup = np.ascontiguousarray(columns['lookup'], dtype=np.int32)
    sizes = np.ascontiguousarray(columns['sizes'], dtype=np.uint32)
    rc = library.opennav_tiles_bounds_graph_new_v1(
        len(columns['owners']), sizes.ctypes.data, n_tiles,
        lookup.ctypes.data if len(lookup) else 0, len(lookup),
        indptr.ctypes.data, indices.ctypes.data if len(indices) else 0,
        bdata.ctypes.data if len(bdata) else 0, len(bdata), ct.byref(handle),
    )
    if rc != 0:
        raise TileIntegrityError('invalid native bounds graph')
    return handle


def _landmark_blob(bounds_blob, count, library=None):
    """`landmarks.bin` for a bound graph (its `bounds.bin` bytes): up to `count` landmarks and their distance table
    (see `opennav_tiles_bounds_landmarks_build_v1`), bound to the bounds digest. None without landmarks."""
    from .native import _library, tile_library_path

    if not count:
        return None
    if library is None:
        library = tile_library_path()
        if not library.exists():  # no native library built: a sidecar without landmarks (plain bound settling)
            return None
    lib = _library(library)
    if not hasattr(lib, 'opennav_tiles_bounds_landmarks_build_v1'):
        return None
    _, columns = decode_tile(bounds_blob)
    n_groups = len(columns['owners'])
    handle = _bounds_graph(lib, columns, len(columns['sizes']))
    try:
        ids = np.zeros(count, dtype=np.uint32)
        table = np.zeros(n_groups * 2 * count, dtype=np.uint32)
        got = ct.c_size_t()
        rc = lib.opennav_tiles_bounds_landmarks_build_v1(handle, count, ids.ctypes.data, table.ctypes.data,
                                                         ct.byref(got))
        if rc != 0:
            raise TileIntegrityError('landmark build failed')
    finally:
        lib.opennav_tiles_bounds_graph_free_v1(handle)
    k = int(got.value)
    if not k:
        return None
    return encode_tile(dict(kind='landmarks', count=k, scale=16, groups=n_groups,
                            bounds_sha256=sha256_bytes(bounds_blob)),
                       dict(ids=ids[:k], table=table[:n_groups * 2 * k]))


def _write_landmarks(directory, index, bounds_blob, count, library, stats):
    (directory / 'landmarks.bin').unlink(missing_ok=True)
    index.pop('landmarks', None)
    blob = _landmark_blob(bounds_blob, count, library) if bounds_blob else None
    if blob is None:
        stats['landmarks'] = 0
        return
    (directory / 'landmarks.bin').write_bytes(blob)
    index['landmarks'] = [len(blob), sha256_bytes(blob)]
    stats['landmarks'] = int(decode_tile(blob)[0]['count'])
    stats['landmark_bytes'] = len(blob)


def _groups(tile, fine, cell_deg=None):
    nodes = tile.c['ghost_dst_node']
    coords = np.column_stack((tile.c['node_lat'][nodes], tile.c['node_lon'][nodes]))
    scale = (1.0 / cell_deg) if cell_deg else (200 if fine else 100)
    cells = np.floor(coords * scale)
    return np.unique(cells, axis=0, return_inverse=True)[1].ravel().astype(np.int32)


def _floor(columns, params):
    """Lower envelope of clamped routing weights for any minute, including traffic off."""
    free = columns['free']
    nonnegative = (min(params.am_amplitude, params.pm_amplitude, params.weekend_scale,
                       params.offpeak_level, *params.class_weight.values()) >= 0
                   and abs(params.dir_weight) <= 1 and params.core_falloff_km > 0
                   and (columns['urban'] >= 0).all() and (columns['dist_core_km'] >= 0).all()
                   and (np.abs(columns['inbound']) <= 1).all())
    times = np.where(free < 0, 4 * free, free if nonnegative else 0.8 * free)
    return np.maximum(columns['route'][columns['route_id']] + times[columns['arc_out']], 1e-6)


def _traffic_hull(params):
    """Exact 2D convex hull of all 2,881 possible (am+pm, am-pm) traffic points for `params`."""
    h = np.arange(1440, dtype=np.float64) / 60.0
    am_w = params.am_amplitude * np.exp(-0.5 * ((h - params.am_peak_hour) / params.peak_width_h) ** 2) + params.offpeak_level
    pm_w = params.pm_amplitude * np.exp(-0.5 * ((h - params.pm_peak_hour) / params.peak_width_h) ** 2)
    ams = np.concatenate(([0.0], am_w, params.weekend_scale * am_w))
    pms = np.concatenate(([0.0], pm_w, params.weekend_scale * pm_w))
    pts = np.unique(np.column_stack((ams + pms, ams - pms)), axis=0)
    if len(pts) <= 2:
        return np.ascontiguousarray(pts, dtype=np.float64)
    pts = pts[np.lexsort((pts[:, 1], pts[:, 0]))]

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower, upper = [], []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0.0:
            lower.pop()
        lower.append(p)
    for p in pts[::-1]:
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0.0:
            upper.pop()
        upper.append(p)
    return np.ascontiguousarray(np.array(lower[:-1] + upper[:-1], dtype=np.float64))


def _overlay_tile(columns, owner, ids, sizes, bases, lookup, params):
    """Group-to-group lower bounds for one tile: (values, destination groups, source groups)."""
    from scipy.sparse import csr_matrix  # scipy only when preparing or on the v1 bounds path
    from scipy.sparse.csgraph import dijkstra
    heads, slots = columns['dst_tile'], columns['dst_slot']
    exits = np.flatnonzero((heads != owner) & (slots != NONE32))
    empty = (np.zeros(0), np.zeros(0, np.int64), np.zeros(0, np.int64))
    if not len(exits):
        return [empty]
    targets = heads[exits]
    indices = bases[targets] + slots[exits] - sizes[targets, 0]
    destinations, inverse = np.unique(lookup[indices], return_inverse=True)
    length = int(sizes[owner].sum())
    graph = csr_matrix((_floor(columns, params), columns['arc_out'], columns['arc_off']), shape=(length, length))
    out = []
    for group in np.unique(ids):
        sources = np.flatnonzero(ids == group) + sizes[owner, 0]
        distances = dijkstra(graph, indices=sources, min_only=True)[exits]
        best = np.full(len(destinations), np.inf)
        np.minimum.at(best, inverse, distances)
        reachable = np.isfinite(best)
        out.append((best[reachable], destinations[reachable].astype(np.int64),
                    np.full(int(reachable.sum()), group, dtype=np.int64)))
    return out


def _overlay_task(task):
    directory, owner, entry, ids, params = task
    w = _WORKER
    with BoundedReader(Path(directory) / 'pages.bin') as stream:
        columns = _columns(stream, owner, {owner: entry})
    return _overlay_tile(columns, owner, ids, w['sizes'], w['bases'], w['lookup'], params)


def _overlay_init(sizes, bases, lookup):
    _WORKER.update(sizes=sizes, bases=bases, lookup=lookup)


def _overlay(store, groups, directory, params, pages, stats, limits=None, workers=1, log=None):
    """Collapse nearby entrances within a tile for a relaxed, directed lower bound only."""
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
    lookup = np.concatenate(groups)
    rows, cols, values = [], [], []
    n_values = 0
    todo = [owner for owner, ids in enumerate(groups) if len(ids)]
    if workers > 1:
        pool = _pool(workers, _overlay_init, (sizes, bases, lookup))
        results = _ordered(pool, _overlay_task,
                           ((str(directory), owner, pages[owner], groups[owner], params) for owner in todo), workers)
    else:
        pool = None
        stream = BoundedReader(directory / 'pages.bin')
        results = (_overlay_tile(_columns(stream, owner, pages), owner, groups[owner], sizes, bases, lookup, params)
                   for owner in todo)
    try:
        for done, (owner, parts) in enumerate(zip(todo, results), start=1):
            stats['page_reads'] += 1
            stats['page_bytes_read'] += pages[owner][1]
            for v, r, c in parts:
                values.append(v)
                rows.append(r)
                cols.append(c)
                n_values += len(v)
            if n_values > limits['max_arcs']:
                stats['bounds_skipped'] = f'more than max_arcs {limits["max_arcs"]} group arcs'
                return None
            if log and done % 200 == 0:
                log(f'bounds: {done}/{len(todo)} tiles, {n_values} arcs')
    finally:
        if pool is not None:
            pool.shutdown(cancel_futures=True)
        else:
            stream.close()
    stats['bound_arcs'] = n_values
    cat = (lambda parts, dtype: np.concatenate(parts).astype(dtype) if parts else np.zeros(0, dtype))
    from scipy.sparse import csr_matrix
    reverse = csr_matrix((cat(values, np.float64), (cat(rows, np.int64), cat(cols, np.int64))),
                         shape=(len(owners), len(owners)))
    return encode_tile({}, dict(owners=np.array(owners, dtype=np.int32), lookup=lookup, sizes=sizes,
                                data=reverse.data, indices=reverse.indices, indptr=reverse.indptr))


# ---- process-parallel preparation (output is byte-identical to one process: results are written in tile order)
_WORKER = {}


def _pool(workers, initializer=None, initargs=()):
    from concurrent.futures import ProcessPoolExecutor
    from multiprocessing import get_context
    return ProcessPoolExecutor(max_workers=workers, mp_context=get_context('spawn'), initializer=initializer,
                               initargs=initargs)


def _ordered(pool, fn, tasks, workers):
    """Results of fn(task) in task order, with at most ~2 tasks per worker in flight (bounded memory)."""
    from collections import deque
    window = deque()
    for task in tasks:
        window.append(pool.submit(fn, task))
        if len(window) >= 2 * workers + 1:
            yield window.popleft().result()
    while window:
        yield window.popleft().result()


def _worker_store(root):
    from .store import TileStore
    store = _WORKER.get(('store', root))
    if store is None:
        store = _WORKER[('store', root)] = TileStore(root)
    return store


def _transit_lib(library):
    from .native import tile_library_path

    key = ('lib', str(library))
    lib = _WORKER.get(key)
    if lib is None:
        lib = ct.PyDLL(str(library or tile_library_path()))
        lib.opennav_tiles_build_transit_v1.argtypes = [
            ct.c_uint32, ct.c_size_t, ct.c_size_t, ct.c_size_t,
            ct.c_void_p, ct.c_void_p, ct.c_void_p, ct.c_void_p,
            ct.c_void_p, ct.c_void_p, ct.c_void_p, ct.c_void_p, ct.c_void_p,
            ct.c_void_p, ct.c_size_t,
            ct.POINTER(ct.c_void_p), ct.POINTER(_TransitBuildView),
        ]
        lib.opennav_tiles_build_transit_v1.restype = ct.c_int32
        lib.opennav_tiles_transit_result_free_v1.argtypes = [ct.c_void_p]
        lib.opennav_tiles_transit_result_free_v1.restype = None
        _WORKER[key] = lib
    return lib


def _transit_blobs(lib, hull, cw_vec, columns, counts, owner, params):
    """Encoded (core, unpack) chunks of one tile, or None when the tile keeps its full page."""
    edges, ghosts, arcs = counts['edges'], counts['ghosts'], counts['arcs']
    u_coeff = np.ascontiguousarray(cw_vec[columns['cls']] * columns['urban'], dtype=np.float64)
    k_rad = np.ascontiguousarray(
        params.dir_weight * columns['inbound'] * np.exp(-columns['dist_core_km'] / params.core_falloff_km),
        dtype=np.float64,
    )
    route_turn = np.ascontiguousarray(columns['route'][columns['route_id']], dtype=np.float64)
    eta_id_u16 = np.ascontiguousarray(columns['eta_id'], dtype=np.uint16)

    handle = ct.c_void_p()
    view = _TransitBuildView()
    try:
        rc = lib.opennav_tiles_build_transit_v1(
            owner, edges, ghosts, arcs,
            columns['arc_off'].ctypes.data, columns['arc_out'].ctypes.data,
            columns['dst_tile'].ctypes.data, columns['dst_slot'].ctypes.data,
            columns['free'].ctypes.data, u_coeff.ctypes.data, k_rad.ctypes.data,
            route_turn.ctypes.data, eta_id_u16.ctypes.data,
            hull.ctypes.data, len(hull),
            ct.byref(handle), ct.byref(view),
        )
        if rc != 0:
            raise TileIntegrityError(f'transit core build failed on tile {owner} (status {rc})')
        if not view.ok:
            return None
        core_cols = dict(
            arc_off=_copy_view(view.arc_off, view.core_edges + view.ghosts + 1, np.int64),
            arc_out=_copy_view(view.arc_out, view.core_arcs, np.uint32),
            c0=_copy_view(view.c0, view.core_arcs, np.float64),
            ca=_copy_view(view.ca, view.core_arcs, np.float64),
            cb=_copy_view(view.cb, view.core_arcs, np.float64),
            dst_tile=_copy_view(view.dst_tile, view.core_edges, np.uint32),
            dst_slot=_copy_view(view.dst_slot, view.core_edges, np.uint32),
            orig_local=_copy_view(view.orig_local, view.core_edges, np.uint32),
        )
        t_local = _copy_view(view.t_local, view.n_tedges, np.uint32)
        root_tree = _copy_view(view.root_tree, view.core_arcs, np.uint32)
        tree_left = _copy_view(view.tree_left, view.n_tree, np.uint32)
        tree_right = _copy_view(view.tree_right, view.n_tree, np.uint32)
        leaf_edge = _copy_view(view.leaf_edge, view.n_leaf, np.uint32)
        if max(view.n_tree, view.n_leaf, view.n_tedges) < 65535:
            root_tree = root_tree.astype(np.uint16)
            tree_left = np.where(tree_left == NONE32, 65535, tree_left).astype(np.uint16)
            tree_right = tree_right.astype(np.uint16)
            leaf_edge = leaf_edge.astype(np.uint16)
        unpack_cols = dict(
            root_tree=root_tree,
            tree_left=tree_left,
            tree_right=tree_right,
            leaf_edge=leaf_edge,
            leaf_eta_id=_copy_view(view.leaf_eta_id, view.n_leaf, np.uint16),
            eta=np.ascontiguousarray(columns['eta'], dtype=np.float64),
            t_local=t_local,
            t_key=np.ascontiguousarray(columns['edge_key'][t_local], dtype=np.uint64),
            t_length=np.ascontiguousarray(columns['length_m'][t_local], dtype=np.float64),
            t_free=np.ascontiguousarray(columns['free'][t_local], dtype=np.float64),
            t_u=np.ascontiguousarray(u_coeff[t_local], dtype=np.float64),
            t_krad=np.ascontiguousarray(k_rad[t_local], dtype=np.float64),
        )
        core_edges = int(view.core_edges)
    finally:
        if handle.value:
            lib.opennav_tiles_transit_result_free_v1(handle)
    core_blob = encode_tile(
        dict(tile_id=owner, kind='core', orig_edges=edges, core_edges=core_edges, ghosts=ghosts),
        core_cols,
    )
    unpack_blob = encode_tile(dict(tile_id=owner, kind='unpack'), unpack_cols)
    return core_blob, unpack_blob


def _transit_task(task):
    directory, owner, entry, counts, params, library = task
    with BoundedReader(Path(directory) / 'pages.bin') as stream:
        columns = _columns(stream, owner, {owner: entry})
    return _transit_blobs(_transit_lib(library), _traffic_hull(params), _vec(params.class_weight), columns, counts,
                          owner, params)


def _build_transit_cores(store, directory, params, pages, stats, library=None, log=None, workers=1):
    """Build exact traffic-invariant affine transit cores (search chunk + unpack chunk) per tile."""
    entries = []
    core_bytes = unpack_bytes = built_tiles = 0
    if workers > 1:
        pool = _pool(workers)
        results = _ordered(pool, _transit_task, ((str(directory), owner, pages[owner], store.tiles[owner], params,
                                                  library) for owner in range(store.n_tiles)), workers)
    else:
        pool = None
        lib, hull, cw_vec = _transit_lib(library), _traffic_hull(params), _vec(params.class_weight)
        stream = BoundedReader(directory / 'pages.bin')
        results = (_transit_blobs(lib, hull, cw_vec, _columns(stream, owner, pages), store.tiles[owner], owner, params)
                   for owner in range(store.n_tiles))
    try:
        with (directory / 'transit.bin').open('xb') as out:
            for owner, blobs in enumerate(results):
                stats['page_reads'] += 1
                stats['page_bytes_read'] += pages[owner][1]
                if blobs is None:
                    entries.append(None)
                    continue
                core_blob, unpack_blob = blobs
                core_entry = [out.tell(), len(core_blob), sha256_bytes(core_blob)]
                out.write(core_blob)
                unpack_entry = [out.tell(), len(unpack_blob), sha256_bytes(unpack_blob)]
                out.write(unpack_blob)
                entries.append([core_entry, unpack_entry])
                core_bytes += len(core_blob)
                unpack_bytes += len(unpack_blob)
                built_tiles += 1
                del blobs, core_blob, unpack_blob
                if log and (owner + 1) % 100 == 0:
                    log(f'transit: {owner + 1}/{store.n_tiles}')
    finally:
        if pool is not None:
            pool.shutdown(cancel_futures=True)
        else:
            stream.close()

    stats['transit_tiles'] = built_tiles
    stats['transit_core_bytes'] = core_bytes
    stats['transit_unpack_bytes'] = unpack_bytes
    return entries


def _identity(store, params):
    return dict(format=compact.FORMAT_V1, package=store.manifest['manifest_hash'], params=asdict(params))


def _identity_matches(index, store, params):
    """A v1 or a compact (v2) sidecar of this package and parameters."""
    wanted = _identity(store, params)
    return (index.get('format') in (compact.FORMAT_V1, compact.FORMAT_V2)
            and all(index[key] == value for key, value in wanted.items() if key != 'format'))


# Order matters: the first differing field is the most fundamental reason (design 7.5).
VALIDITY_FIELDS = ('schema', 'profile', 'data_version', 'tile_sha256', 'package', 'cost_model', 'time_key',
                   'params_key')


def _sha(obj):
    return sha256_bytes(json.dumps(obj, sort_keys=True, separators=(',', ':')).encode())


def _cost_model_hash():
    """Content hash of the code that turns stored inputs into weights (turn model, traffic model).
    Any edit to `engine/profile.py` changes it, so stale shortcuts are refused rather than trusted."""
    import inspect
    from ..engine import profile
    try:
        return sha256_bytes(inspect.getsource(profile).encode())
    except (OSError, TypeError):  # no source shipped: refuse to vouch for any sidecar
        return 'unavailable'


def validity_key(store, params, profile=None):
    """The full validity key of every shortcut in a prepared sidecar (design 7.5).

    Each page, bound graph and transit core is derived from exactly one source tile plus `params`, so a
    shortcut "spans" its tile; the key lists every tile's SHA-256. Transit cores are exact for every
    minute (and `traffic=False`) under `params`, so the time key is that whole domain plus a hash of the
    convex hull of all traffic points it was built over; a change to the time model is a mismatch."""
    hull = _traffic_hull(params)
    return dict(
        schema='native-car-pages-v1',
        profile=profile or store.manifest.get('profile'),
        data_version=store.data_version,
        tile_sha256=[tile['sha256'] for tile in store.tiles],
        package=store.manifest['manifest_hash'],
        cost_model=_cost_model_hash(),
        time_key=dict(domain='every-minute+free', hull_sha256=sha256_bytes(np.ascontiguousarray(hull).tobytes())),
        params_key=_sha(asdict(params)),
    )


def validity_mismatch(stored, wanted):
    """Names of the differing validity fields, most fundamental first; `stale_tiles` lists tile ids."""
    if not isinstance(stored, dict):
        return ['missing'], []
    fields = [name for name in VALIDITY_FIELDS if stored.get(name) != wanted[name]]
    stale = []
    if 'tile_sha256' in fields and isinstance(stored.get('tile_sha256'), list) \
            and len(stored['tile_sha256']) == len(wanted['tile_sha256']):
        stale = [i for i, (a, b) in enumerate(zip(stored['tile_sha256'], wanted['tile_sha256'])) if a != b]
    return fields, stale


def _columns(stream, owner, pages):
    offset, size, digest = pages[owner]
    stream.seek(offset)
    data = stream.read(size)
    if len(data) != size or sha256_bytes(data) != digest:
        raise TileIntegrityError(f'native page {owner}: SHA-256 does not match the index')
    header, columns = decode_tile(data)
    if header['tile_id'] != owner:
        raise TileIntegrityError('incorrect native page owner')
    return columns


def _encode(tile, params):
    shell = tile.shell(params)
    columns = {key: tile.c[key] for key in ('edge_key', 'length_m', 'arc_off', 'arc_out', 'dst_tile',
                                           'dst_slot', 'cls', 'urban', 'inbound', 'dist_core_km')}
    columns['free'] = tile._free_time(shell, params)
    incoming = tile.c['arc_in'].astype(np.int64)
    outgoing = tile.c['arc_out'].astype(np.int64)
    for name, routing in (('route', True), ('eta', False)):
        turns = shell.turn_costs(incoming, outgoing, routing=routing) if tile.n_arcs else np.zeros(0)
        values, ids = np.unique(turns, return_inverse=True)
        columns[name] = values
        columns[name + '_id'] = ids.ravel().astype(np.min_scalar_type(max(0, len(values) - 1)))
    return encode_tile(dict(tile_id=tile.id), columns)


def _bounds_wanted(store, limits):
    limits = {**BOUND_LIMITS, **(limits or {})}
    return (store.n_tiles <= limits['max_tiles']
            and sum(tile['ghosts'] for tile in store.tiles) <= limits['max_ghosts'])


def _tile_parts(store, owner, params, fine_bounds, cell_deg, snap_index, want_groups):
    tile = store.load(owner)
    snap = snap_page_parts(tile) if snap_index else None
    groups = _groups(tile, fine_bounds, cell_deg) if want_groups else None
    return _encode(tile, params), snap, groups


def _tile_parts_task(task):
    root, owner, *rest = task
    return _tile_parts(_worker_store(root), owner, *rest)


def _groups_task(task):
    root, owner, cell_deg = task
    return _groups(_worker_store(root).load(owner), False, cell_deg)


def prepare_pages(store, directory, params=None, *, fine_bounds=False, snap_index=False,
                  transit_core=False, library=None, bounds_cell_deg=None, bounds_limits=None, workers=1, log=None,
                  landmarks=LANDMARKS):
    """Write a new immutable sidecar directory, publishing its index last.

    The optional lower-bound graph groups each tile's incoming ghosts by geographic cells of 0.01 degree
    (0.005 with `fine_bounds`) and is skipped above `BOUND_LIMITS`. For multi-state packages pass a coarser
    `bounds_cell_deg` (for example 0.05) and higher `bounds_limits`; `stats` reports the group and arc counts
    and why a bound graph was skipped. The cells only change how tight the (always valid) bound is.

    `workers > 1` spreads the per-tile work over that many processes (each opens the package itself, so
    `store` must be an unmodified package on disk). Files are written in tile order: the sidecar is
    byte-identical to `workers=1`."""
    params = params or Params.load()
    store.check_params(params)
    if not store.check_tiles:
        raise ValueError('page preparation requires checked source tiles')
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=False)
    index = _identity(store, params)
    index['validity'] = validity_key(store, params)
    index['pages'] = []
    groups = [] if _bounds_wanted(store, bounds_limits) else None
    if snap_index:
        index[SNAP_INDEX_KEY] = []
    args = (params, fine_bounds, bounds_cell_deg, snap_index, groups is not None)
    pool = _pool(workers) if workers > 1 else None
    if pool is not None:
        parts = _ordered(pool, _tile_parts_task, ((str(store.root), owner, *args) for owner in range(store.n_tiles)),
                         workers)
    else:
        parts = (_tile_parts(store, owner, *args) for owner in range(store.n_tiles))
    snap_file = (directory / 'snap.bin').open('xb') if snap_index else nullcontext()
    try:
        with snap_file as blocks, (directory / 'pages.bin').open('xb') as stream:
            for owner, (data, snap, tile_groups) in enumerate(parts):
                if blocks is not None:
                    index[SNAP_INDEX_KEY].append(write_snap_parts(owner, *snap, blocks))
                if groups is not None:
                    groups.append(tile_groups)
                index['pages'].append([stream.tell(), len(data), sha256_bytes(data)])
                stream.write(data)
                del data, snap
                if log and (owner + 1) % 100 == 0:
                    log(f'pages: {owner + 1}/{store.n_tiles}')
    finally:
        if pool is not None:
            pool.shutdown(cancel_futures=True)
    stats = dict(page_reads=0, page_bytes_read=0)
    if groups is None:
        stats['bounds_skipped'] = 'tile or ghost count above limits'
    else:
        overlay = _overlay(store, groups, directory, params, index['pages'], stats, bounds_limits, workers, log)
        if overlay:
            (directory / 'bounds.bin').write_bytes(overlay)
            index['bounds'] = [len(overlay), sha256_bytes(overlay)]
            if bounds_cell_deg:
                index['bounds_cell_deg'] = bounds_cell_deg
            _write_landmarks(directory, index, overlay, landmarks, library, stats)
        if log:
            log(f"bounds: {stats.get('bound_groups')} groups, {stats.get('bound_arcs')} arcs, "
                f"skipped: {stats.get('bounds_skipped')}")
    if transit_core:
        index['transit_core_v1'] = _build_transit_cores(store, directory, params, index['pages'], stats, library,
                                                         log=log, workers=workers)
    index['manifest_hash'] = manifest_hash(index)
    (directory / 'index.json').write_text(json.dumps(index, sort_keys=True))
    return stats


def prepare_bounds(store, directory, params=None, *, cell_deg, limits=None, workers=1, log=None,
                   landmarks=LANDMARKS, library=None):
    """Recompute only the lower-bound graph of an existing sidecar with another cell size (offline; no router
    may have the sidecar open). Pages, snap blocks and transit cores are untouched; the index is re-hashed
    and replaced atomically. Returns the same statistics as `prepare_pages`."""
    params = params or Params.load()
    directory = Path(directory)
    index = json.loads((directory / 'index.json').read_text())
    if index['manifest_hash'] != manifest_hash(index) or len(index['pages']) != store.n_tiles:
        raise TileIntegrityError('invalid native page index')
    if any(index[key] != value for key, value in _identity(store, params).items()):
        raise TileMismatchError('rebuild native pages for this package and profile')
    stats = dict(page_reads=0, page_bytes_read=0)
    index.pop('bounds', None)
    index.pop('bounds_cell_deg', None)
    index.pop('landmarks', None)
    (directory / 'bounds.bin').unlink(missing_ok=True)
    (directory / 'landmarks.bin').unlink(missing_ok=True)
    if _bounds_wanted(store, limits):
        if workers > 1:
            pool = _pool(workers)
            try:
                groups = list(_ordered(pool, _groups_task,
                                       ((str(store.root), owner, cell_deg) for owner in range(store.n_tiles)), workers))
            finally:
                pool.shutdown(cancel_futures=True)
        else:
            groups = [_groups(store.load(owner), False, cell_deg) for owner in range(store.n_tiles)]
        if log:
            log(f'bounds: grouped {store.n_tiles} tiles')
        overlay = _overlay(store, groups, directory, params, index['pages'], stats, limits, workers, log)
        if overlay:
            (directory / 'bounds.bin').write_bytes(overlay)
            index['bounds'] = [len(overlay), sha256_bytes(overlay)]
            index['bounds_cell_deg'] = cell_deg
            _write_landmarks(directory, index, overlay, landmarks, library, stats)
    else:
        stats['bounds_skipped'] = 'tile or ghost count above limits'
    index['manifest_hash'] = manifest_hash(index)
    tmp = directory / 'index.json.tmp'
    tmp.write_text(json.dumps(index, sort_keys=True))
    tmp.replace(directory / 'index.json')
    return stats


def _read_index(store, directory, params):
    index = json.loads((directory / 'index.json').read_text())
    if index['manifest_hash'] != manifest_hash(index) or len(index['pages']) != store.n_tiles:
        raise TileIntegrityError('invalid native page index')
    if not _identity_matches(index, store, params):
        raise TileMismatchError('rebuild native pages for this package and profile')
    return index


def _publish_index(directory, index):
    index['manifest_hash'] = manifest_hash(index)
    tmp = directory / 'index.json.tmp'
    tmp.write_text(json.dumps(index, sort_keys=True))
    tmp.replace(directory / 'index.json')


def prepare_landmarks(store, directory, params=None, *, count=LANDMARKS, library=None):
    """(Re)compute only `landmarks.bin` of an existing sidecar from its `bounds.bin` (offline; no router may have
    the sidecar open). `count=0` removes them. Returns the statistics (`landmarks`, `landmark_bytes`)."""
    params = params or Params.load()
    directory = Path(directory)
    index = _read_index(store, directory, params)
    if 'bounds' not in index:
        raise ValueError('the sidecar has no bound graph')
    size, digest = index['bounds']
    blob = (directory / 'bounds.bin').read_bytes()
    if len(blob) != size or sha256_bytes(blob) != digest:
        raise TileIntegrityError('invalid native bounds digest')
    stats = {}
    _write_landmarks(directory, index, blob, count, library, stats)
    _publish_index(directory, index)
    return stats


class _TransitCoreEntry:
    __slots__ = ('data', 'page', 'size', 'ub_root', 'ub_off', 'ub_size', 'ub_sha')

    def __init__(self, header, data, layout, size, compact_format=False):
        self.data = data
        self.size = size
        self.ub_root = self.ub_off = self.ub_size = self.ub_sha = None
        core_edges = int(header['core_edges'])
        ghosts = int(header['ghosts'])
        shape = layout['arc_out'][1]
        if len(shape) != 1:
            raise TileIntegrityError('invalid transit core column')
        core_arcs = shape[0]
        base = _buffer_address(data)

        def address(name, dtype, count):
            addr = _column_address(base, layout, name, np.dtype(dtype), count)
            if addr is None or not 0 <= count <= NONE32:
                raise TileIntegrityError('invalid transit core column')
            return addr

        if compact_format:
            # v2: a core without traffic has no affine columns (null pointers: the weight is c0), and carries
            # the directory of its unpack blocks
            if header.get('core_format') != 2 or bool(header.get('static')) != ('ca' not in layout) \
                    or ('ca' in layout) != ('cb' in layout):
                raise TileIntegrityError('invalid compact transit core')
            directory = layout_columns(data, {k: layout[k] for k in ('ub_root', 'ub_off', 'ub_size', 'ub_sha')})
            ub_root, ub_off, ub_size, ub_sha = (directory[k] for k in ('ub_root', 'ub_off', 'ub_size', 'ub_sha'))
            n_blocks = len(ub_root) - 1
            if (ub_root.dtype != np.uint32 or ub_off.dtype != np.uint64 or ub_size.dtype != np.uint32
                    or ub_sha.dtype != np.uint8 or ub_root.ndim != 1 or n_blocks < 0
                    or ub_off.shape != (n_blocks,) or ub_size.shape != (n_blocks,) or ub_sha.shape != (n_blocks, 32)
                    or int(ub_root[0]) != 0 or int(ub_root[-1]) != core_arcs
                    or (n_blocks and not (np.diff(ub_root.astype(np.int64)) > 0).all())):
                raise TileIntegrityError('invalid unpack block directory')
            self.ub_root, self.ub_off, self.ub_size, self.ub_sha = ub_root, ub_off, ub_size, ub_sha
            affine = 'ca' in layout
        else:
            affine = True

        self.page = _CorePage(
            int(header['tile_id']), int(header['orig_edges']), core_edges, ghosts, core_arcs,
            address('arc_off', np.int64, core_edges + ghosts + 1),
            address('arc_out', np.uint32, core_arcs),
            address('c0', np.float64, core_arcs),
            address('ca', np.float64, core_arcs) if affine else None,
            address('cb', np.float64, core_arcs) if affine else None,
            address('dst_tile', np.uint32, core_edges),
            address('dst_slot', np.uint32, core_edges),
        )


class QueryPages:
    def __init__(self, store, directory, params, budget, library=None, profile=None):
        self.directory = Path(directory)
        try:
            index = json.loads((self.directory / 'index.json').read_text())
            if index['manifest_hash'] != manifest_hash(index) or len(index['pages']) != store.n_tiles:
                raise TileIntegrityError('invalid native page index')
            # Fail closed on the full shortcut validity key (design 7.5), never "best effort".
            wanted = validity_key(store, params, profile)
            fields, stale = validity_mismatch(index.get('validity'), wanted)
            if fields:
                detail = f' (stale tiles {stale})' if stale else ''
                raise TileMismatchError(f"shortcut validity key mismatch: {', '.join(fields)}{detail}; "
                                        'rebuild native pages for this package, profile and parameters')
            if not _identity_matches(index, store, params):
                raise TileMismatchError('rebuild native pages for this package and profile')
            self.compact = index['format'] == compact.FORMAT_V2
            if self.compact and not (library is not None and hasattr(library, 'opennav_tiles_unpack_blocks_v1')
                                     and hasattr(library, 'opennav_tiles_reweight_v1')):
                raise TileMismatchError('a compact sidecar needs the native tile library with unpack blocks')
            self.pages = index['pages']
            self.snap_entries = index.get('snap_blocks_v1')  # v1 (Python reader); v2 below (native)
            self.snap_entries_v2 = index.get(SNAP_INDEX_KEY)
            self.transit_entries = index.get('transit_core_v2' if self.compact else 'transit_core_v1')
            self.path = self.directory / 'pages.bin'
            if self.path.stat().st_size != sum(size for _, size, _ in self.pages):
                raise TileIntegrityError('incorrect native page file size')
            self.details_path = self.directory / 'details.bin' if self.compact else None
            if self.compact and (index.get('detail_edges') != compact.DETAIL_EDGES
                                 or self.details_path.stat().st_size != index['details']):
                raise TileIntegrityError('incorrect native detail file')
            self.transit_path = self.directory / 'transit.bin' if self.transit_entries is not None else None
            if self.transit_entries is not None:
                if len(self.transit_entries) != store.n_tiles:
                    raise TileIntegrityError('incorrect transit core entry count')
                # v1: [core entry, unpack entry]; v2: [core entry, [first block offset, block bytes]]
                expected_size = sum(
                    c[1] + u[1] for pair in self.transit_entries if pair is not None for c, u in (pair,)
                )
                if self.transit_path.stat().st_size != expected_size:
                    raise TileIntegrityError('incorrect transit core file size')
        except (KeyError, ValueError, TypeError, OSError) as error:
            raise TileIntegrityError('cannot open native page index') from error
        self.params = params
        self.budget = budget
        self.tiles = store.tiles
        self._cw_vec = np.ascontiguousarray(_vec(params.class_weight), dtype=np.float64)
        self.reads = self.bytes_read = 0
        self.decoded = OrderedDict()
        self.resident = self.hits = self.evictions = 0
        self.transit_cache = OrderedDict()
        # Pointer to each resident search core's page (null otherwise), so the kernel can sweep a run of
        # resident cores without a round trip per sweep. Kept in step with `transit_cache`.
        self.core_table = (ct.c_void_p * store.n_tiles)() if self.transit_entries is not None else None
        self.transit_resident = self.transit_reads = self.transit_bytes_read = 0
        self.transit_hits = self.transit_evictions = 0
        self.detail_reads = self.detail_hits = 0
        self._details_stream = None
        self._details_fin = None
        self._pages_stream = None
        self._pages_fin = None
        self._transit_stream = None
        self._transit_fin = None
        self.bound_bytes = 0
        self.landmarks = self.landmark_bytes = 0
        self.bounds_handle = None
        self._bounds_fin = None
        if 'bounds' in index and index['bounds'][0] <= budget:
            size, digest = index['bounds']
            with BoundedReader(self.directory / 'bounds.bin') as stream:
                data = stream.read(size + 1)
            if len(data) != size or sha256_bytes(data) != digest:
                raise TileIntegrityError('invalid native bounds digest')
            _, columns = decode_tile(data)
            self.owners = columns['owners']
            self.lookup = columns['lookup']
            self.sizes = columns['sizes']
            expected = [(tile['edges'], tile['ghosts']) for tile in store.tiles]
            if (self.sizes.dtype != np.uint32 or not self.sizes.flags.aligned or not self.sizes.flags.c_contiguous
                    or not np.array_equal(self.sizes, expected)
                    or self.lookup.shape != (sum(row[1] for row in expected),)):
                raise TileIntegrityError('invalid native bound dimensions')
            self.reverse = (columns['data'], columns['indices'], columns['indptr'])  # CSR parts; v1 `bounds` only
            self.bound_bytes = size
            if library is not None and hasattr(library, 'opennav_tiles_bounds_graph_new_v1'):
                handle = _bounds_graph(library, columns, len(expected))
                self.bounds_handle = handle
                self._bounds_fin = weakref.finalize(self, library.opennav_tiles_bounds_graph_free_v1, handle)
                if 'landmarks' in index and hasattr(library, 'opennav_tiles_bounds_graph_set_landmarks_v1') \
                        and size + index['landmarks'][0] <= budget:
                    self._load_landmarks(library, index, digest, len(self.owners))

    def _load_landmarks(self, library, index, bounds_digest, n_groups):
        size, digest = index['landmarks']
        with BoundedReader(self.directory / 'landmarks.bin') as stream:
            data = stream.read(size + 1)
        if len(data) != size or sha256_bytes(data) != digest:
            raise TileIntegrityError('invalid landmark digest')
        header, columns = decode_tile(data)
        count, table = int(header.get('count', 0)), columns.get('table')
        if (header.get('kind') != 'landmarks' or header.get('bounds_sha256') != bounds_digest
                or header.get('scale') != 16 or header.get('groups') != n_groups or table is None
                or table.dtype != np.uint32 or table.shape != (n_groups * 2 * count,)):
            raise TileIntegrityError('landmarks do not match the bound graph')
        table = np.ascontiguousarray(table)
        rc = library.opennav_tiles_bounds_graph_set_landmarks_v1(self.bounds_handle, count,
                                                                  table.ctypes.data if len(table) else 0, len(table))
        if rc != 0:
            raise TileIntegrityError('invalid landmark table')
        self.landmarks = count
        self.landmark_bytes = table.nbytes  # only the Rust copy is kept

    def _get_pages_stream(self):
        if self._pages_stream is None or self._pages_stream.closed:
            stream = BoundedReader(self.path)
            self._pages_stream = stream
            self._pages_fin = weakref.finalize(self, stream.close)
        return self._pages_stream

    def _get_transit_stream(self):
        if self._transit_stream is None or self._transit_stream.closed:
            stream = BoundedReader(self.transit_path)
            self._transit_stream = stream
            self._transit_fin = weakref.finalize(self, stream.close)
        return self._transit_stream

    def _get_details_stream(self):
        if self._details_stream is None or self._details_stream.closed:
            stream = BoundedReader(self.details_path)
            self._details_stream = stream
            self._details_fin = weakref.finalize(self, stream.close)
        return self._details_stream

    # Small checked pieces (detail and unpack blocks) are read in runs of consecutive blocks: one read and one
    # admission per run, each block still checked by its own SHA-256. A block run never spans a gap, so the
    # bytes read are exactly the blocks used.
    _RUN_BYTES = 256 * 1024

    @staticmethod
    def _runs(blocks, spans):
        """Consecutive blocks (sorted ids) grouped into runs whose file ranges touch, up to `_RUN_BYTES`."""
        runs, run = [], []
        for b in blocks:
            if run and (b != run[-1] + 1 or spans[b][1] - spans[run[0]][0] > QueryPages._RUN_BYTES):
                runs.append(run)
                run = []
            run.append(b)
        if run:
            runs.append(run)
        return runs

    def _admit_many(self, items, admit):
        """Keep checked pieces `[(key, size, value)]` in the transit LRU while the budget allows."""
        total = sum(size for _, size, _ in items)
        available, pinned = admit(total)
        if total <= available:
            self.trim(available - total, pinned=pinned)
        for key, size, value in items:
            if self.resident + self.transit_resident + size <= available:
                self.transit_cache[key] = (size, value)
                self.transit_resident += size

    def details(self, owner, columns, blocks, admit):
        """{block: (edge keys, lengths)} for detail blocks `blocks` of compact page `owner` (`columns`, already
        checked). `admit(size)` makes room and returns (available bytes, pinned pages)."""
        out, missing = {}, []
        cache = self.transit_cache
        for block in blocks:
            hit = cache.get(('detail', (owner, block)))
            if hit is None:
                missing.append(block)
            else:
                cache.move_to_end(('detail', (owner, block)))
                self.detail_hits += 1
                out[block] = hit[1]
        if not missing:
            return out
        edges = int(self.tiles[owner]['edges'])
        offsets, shas = columns['detail_off'], columns['detail_sha']
        n_blocks = -(-edges // compact.DETAIL_EDGES)
        if (offsets.dtype != np.uint64 or offsets.shape != (n_blocks + 1,) or shas.dtype != np.uint8
                or shas.shape != (n_blocks, 32) or min(missing) < 0 or max(missing) >= n_blocks):
            raise TileIntegrityError(f'native page {owner}: invalid detail directory')
        spans = {b: (int(offsets[b]), int(offsets[b + 1])) for b in missing}
        if any(not 0 <= lo <= hi for lo, hi in spans.values()):
            raise TileIntegrityError(f'native page {owner}: invalid detail directory')
        stream = self._get_details_stream()
        items = []
        for run in self._runs(sorted(missing), spans):
            first = spans[run[0]][0]
            stream.seek(first)
            data = stream.read(spans[run[-1]][1] - first)
            self.detail_reads += 1
            self.bytes_read += len(data)
            view = memoryview(data)
            for b in run:
                lo, hi = spans[b]
                value = compact.detail_block(view[lo - first:hi - first], shas[b], owner, b, edges)
                out[b] = value
                items.append((('detail', (owner, b)), hi - lo, value))
        self._admit_many(items, admit)
        return out

    def unpack_blocks(self, requests, admit):
        """{(owner, block): checked bytes (an aligned u8 array)} for `requests`, a list of (owner, compact core of
        that tile, sorted block ids). Missing blocks are read in runs of consecutive blocks and admitted once."""
        out = {}
        cache = self.transit_cache
        items = []
        stream = None
        for owner, core, blocks in requests:
            missing = []
            for block in blocks:
                key = ('ublock', (owner, block))
                hit = cache.get(key)
                if hit is None:
                    missing.append(block)
                else:
                    cache.move_to_end(key)
                    self.transit_hits += 1
                    out[(owner, block)] = hit[1]
            if not missing:
                continue
            if missing[0] < 0 or missing[-1] >= len(core.ub_size):
                raise TileIntegrityError(f'transit unpack {owner}: no such block')
            first_byte, total = self.transit_entries[owner][1]
            spans = {}
            for b in missing:
                lo = int(core.ub_off[b])
                hi = lo + int(core.ub_size[b])
                if not first_byte <= lo <= hi <= first_byte + total:
                    raise TileIntegrityError(f'transit unpack {owner}: block {b} outside the tile span')
                spans[b] = (lo, hi)
            if stream is None:
                stream = self._get_transit_stream()
            for run in self._runs(missing, spans):
                first, last = spans[run[0]][0], spans[run[-1]][1]
                stream.seek(first)
                data = stream.read(last - first)
                if len(data) != last - first:
                    raise TileIntegrityError(f'transit unpack {owner}: short read')
                self.transit_reads += 1
                self.transit_bytes_read += len(data)
                whole = np.frombuffer(data, dtype=np.uint8)
                for b in run:
                    lo, hi = spans[b]
                    piece = whole[lo - first:hi - first]
                    if hashlib.sha256(piece).digest() != core.ub_sha[b].tobytes():
                        raise TileIntegrityError(f'transit unpack {owner}: block {b} does not match')
                    if piece.ctypes.data % 8:
                        piece = piece.copy()
                    out[(owner, b)] = piece
                    items.append((('ublock', (owner, b)), hi - lo, piece))
        if items:
            self._admit_many(items, admit)
        return out

    @property
    def total_resident(self):
        return self.resident + self.transit_resident

    def has_transit(self, owner):
        return self.transit_entries is not None and self.transit_entries[owner] is not None

    def bounds(self, targets, cache):
        '''Price the last entry into a goal tile; earlier visits may exit again.'''
        from scipy.sparse import csr_matrix
        from scipy.sparse.csgraph import dijkstra
        goals = {}
        for point in targets:
            goals.setdefault(point.tile, []).append(point.local)
        count = len(self.owners)
        final = np.full(count, np.inf)
        for owner, edges in goals.items():
            if not self.sizes[owner, 1]:
                continue
            entry = cache.page(owner)
            columns = entry.c
            size = int(self.sizes[owner].sum())
            graph = csr_matrix((columns['weights'], columns['arc_out'], columns['arc_off']), shape=(size, size))
            distances = dijkstra(graph.T, indices=edges, min_only=True)
            start = int(self.sizes[:owner, 1].sum())
            ghosts = distances[self.sizes[owner, 0]:]
            np.minimum.at(final, self.lookup[start:start + len(ghosts)], ghosts)
            del entry, columns, graph
        groups = np.flatnonzero(np.isfinite(final))
        reverse = csr_matrix(self.reverse, shape=(count, count))
        augmented = csr_matrix((np.concatenate((reverse.data, final[groups])),
                                np.concatenate((reverse.indices, groups.astype(np.int32))),
                                np.append(reverse.indptr, np.int32(reverse.nnz + len(groups)))),
                               shape=(count + 1, count + 1))
        return dijkstra(augmented, indices=count)[self.lookup]

    def trim(self, available, pinned=()):
        available = max(0, available)
        while self.resident + self.transit_resident > available:
            victim = next((o for o in self.decoded if o not in pinned), None)
            if victim is not None:
                self.decoded.pop(victim)
                self.resident -= self.pages[victim][1]
                self.evictions += 1
            elif self.transit_cache:
                (kind, owner), (size, _) = self.transit_cache.popitem(last=False)
                if kind == 'core':
                    self.core_table[owner] = None
                self.transit_resident -= size
                self.transit_evictions += 1
            else:
                break

    def load(self, stream, owner, available, pinned=()):
        if owner in self.decoded:
            self.decoded.move_to_end(owner)
            self.hits += 1
            return self.decoded[owner]
        if stream is None:
            stream = self._get_pages_stream()
        size = self.pages[owner][1]
        columns = _columns(stream, owner, self.pages)
        self.reads += 1
        self.bytes_read += size
        if size <= available:
            self.trim(available - size, pinned=pinned)
            if self.resident + self.transit_resident + size <= available:
                self.decoded[owner] = columns
                self.resident += size
        return columns

    def _load_transit_chunk(self, owner, slot_idx, kind, available, pinned=()):
        key = (kind, owner)
        if key in self.transit_cache:
            self.transit_cache.move_to_end(key)
            self.transit_hits += 1
            return self.transit_cache[key][1]
        entry = self.transit_entries[owner][slot_idx]
        offset, size, digest = entry
        stream = self._get_transit_stream()
        stream.seek(offset)
        data = stream.read(size)
        if len(data) != size or sha256_bytes(data) != digest:
            raise TileIntegrityError(f'transit {kind} {owner}: SHA-256 does not match the index')
        header, layout = tile_layout(data)
        if header.get('tile_id') != owner or header.get('kind') != kind:
            raise TileIntegrityError(f'incorrect transit {kind} header for tile {owner}')
        self.transit_reads += 1
        self.transit_bytes_read += size
        obj = (_TransitCoreEntry(header, data, layout, size, self.compact) if kind == 'core'
               else _UnpackColumns(data, layout))
        if size <= available:
            self.trim(available - size, pinned=pinned)
            if self.resident + self.transit_resident + size <= available:
                self.transit_cache[key] = (size, obj)
                if kind == 'core':
                    self.core_table[owner] = ct.addressof(obj.page)
                self.transit_resident += size
        return obj

    def load_core(self, owner, available, pinned=()):
        return self._load_transit_chunk(owner, 0, 'core', available, pinned=pinned)

    def load_unpack(self, owner, available, pinned=()):
        return self._load_transit_chunk(owner, 1, 'unpack', available, pinned=pinned)

    def peak_scalars(self, departure, traffic):
        if not traffic:
            return 0.0, 0.0, 0.0, 0.0, 0
        p = self.params
        h = departure.hour + departure.minute / 60.0
        am = p.am_amplitude * math.exp(-0.5 * ((h - p.am_peak_hour) / p.peak_width_h) ** 2)
        pm = p.pm_amplitude * math.exp(-0.5 * ((h - p.pm_peak_hour) / p.peak_width_h) ** 2)
        scale = p.weekend_scale if departure.weekday() >= 5 else 1.0
        am = scale * (am + p.offpeak_level)
        pm = scale * pm
        return am, pm, am + pm, am - pm, 1

    def _widen(self, owner, columns, details):
        """Search columns of a compact page in the v1 types (query-local copies), with lazy edge keys and
        lengths. Returns (columns, bytes of the copies)."""
        out = dict(columns)
        out['arc_off'] = compact.widen_offsets(columns['arc_off'])
        for key in ('arc_out', 'dst_tile', 'dst_slot'):
            out[key] = compact.widen_u32(columns[key])
        extra = sum(out[key].nbytes for key in ('arc_off', 'arc_out', 'dst_tile', 'dst_slot')
                    if out[key] is not columns[key])
        edges = int(self.tiles[owner]['edges'])
        if details is None:
            def details(blocks):
                return self.details(owner, columns, blocks, lambda size: (self.budget, ()))
        resolved = {}  # blocks this query has already checked, shared by both columns
        out['edge_key'] = compact.DetailColumn(details, 0, edges, resolved)
        out['length_m'] = compact.DetailColumn(details, 1, edges, resolved)
        return out, extra

    def reweight(self, owner, columns, departure, traffic, library=None, details=None):
        counts = self.tiles[owner]
        edges, arcs = counts['edges'], counts['arcs']
        extra = 0
        static = False
        if self.compact:
            columns, extra = self._widen(owner, columns, details)
            static = 'urban' not in columns
            if library is None or not hasattr(library, 'opennav_tiles_reweight_v1'):
                raise TileMismatchError('a compact sidecar needs the native tile library')
        if library is not None and hasattr(library, 'opennav_tiles_reweight_v1'):
            am, pm, _, _, has_traffic = self.peak_scalars(departure, traffic)
            if static:
                # every urban weight is 0, so each traffic factor is exactly 1 and the time is the free time:
                # the same bits as reweighting with the dropped columns. The column pointers are not read.
                has_traffic = 0
                columns = dict(columns, cls=columns['free'], urban=columns['free'], inbound=columns['free'],
                               dist_core_km=columns['free'])
            times = np.empty(edges, dtype=np.float64)
            weights = np.empty(arcs, dtype=np.float64)
            route = columns['route']
            route_id = columns['route_id']
            rc = library.opennav_tiles_reweight_v1(
                edges, arcs,
                columns['free'].ctypes.data if edges else 0,
                columns['cls'].ctypes.data if edges else 0,
                columns['urban'].ctypes.data if edges else 0,
                columns['inbound'].ctypes.data if edges else 0,
                columns['dist_core_km'].ctypes.data if edges else 0,
                self._cw_vec.ctypes.data, len(self._cw_vec),
                am, pm, self.params.dir_weight, self.params.core_falloff_km, has_traffic,
                route.ctypes.data if len(route) else 0, len(route),
                route_id.ctypes.data if arcs else 0, route_id.dtype.itemsize,
                columns['arc_out'].ctypes.data if arcs else 0,
                times.ctypes.data if edges else 0,
                weights.ctypes.data if arcs else 0,
            )
            if rc != 0:
                raise TileIntegrityError('invalid turn weights for native search')
        else:
            shell = CostModel.__new__(CostModel)
            shell.g = SimpleNamespace(cls=columns['cls'])
            shell.p = self.params
            shell._urban = columns['urban']
            shell._geo_cache = columns['inbound'], columns['dist_core_km']
            shell.free_time = columns['free']
            times = shell.edge_times(departure, traffic)
            weights = columns['route'][columns['route_id']] + times[columns['arc_out']]
            np.maximum(weights, 1e-6, out=weights)
        tile = SimpleNamespace(id=owner, n_edges=edges, n_ghosts=counts['ghosts'],
                               n_arcs=arcs, c=columns, extra_nbytes=extra)
        return tile, times, weights
