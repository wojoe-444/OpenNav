"""Offline, profile-bound search pages. One checked tile at a time, no graph load."""
from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager, nullcontext
import ctypes as ct
from dataclasses import asdict
import hashlib
import json
import math
import os
from pathlib import Path
import threading
from types import SimpleNamespace
import warnings
import weakref

import numpy as np

from ..engine.profile import CostModel, Params, _vec
from .manifest import manifest_hash
from . import fileio
from .fileio import BoundedReader
from .format import decode_tile, encode_tile, layout_columns, tile_layout
from .keys import NONE32, TileError, TileIntegrityError, TileMismatchError, sha256_bytes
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


def _bounds_graph(library, columns, n_tiles, compact=False):
    """A Rust `BoundsGraph` handle for decoded `bounds.bin` columns (the caller frees it). With `compact` (and a
    library that has it) the graph keeps its weights as rounded-down f32: half the weight bytes, still exact
    routes (see `BoundsGraph::compact`). Returns (handle, whether the weights are f32)."""
    handle = ct.c_void_p()
    indptr = np.ascontiguousarray(columns['indptr'], dtype=np.int32)
    indices = np.ascontiguousarray(columns['indices'], dtype=np.int32)
    bdata = np.ascontiguousarray(columns['data'], dtype=np.float64)
    lookup = np.ascontiguousarray(columns['lookup'], dtype=np.int32)
    sizes = np.ascontiguousarray(columns['sizes'], dtype=np.uint32)
    args = (len(columns['owners']), sizes.ctypes.data, n_tiles,
            lookup.ctypes.data if len(lookup) else 0, len(lookup),
            indptr.ctypes.data, indices.ctypes.data if len(indices) else 0,
            bdata.ctypes.data if len(bdata) else 0, len(bdata))
    done = ct.c_uint32(0)
    if compact and hasattr(library, 'opennav_tiles_bounds_graph_new_v2'):
        rc = library.opennav_tiles_bounds_graph_new_v2(*args, 1, ct.byref(done), ct.byref(handle))
    else:
        rc = library.opennav_tiles_bounds_graph_new_v1(*args, ct.byref(handle))
    if rc != 0:
        raise TileIntegrityError('invalid native bounds graph')
    return handle, bool(done.value)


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
    handle, _ = _bounds_graph(lib, columns, len(columns['sizes']))  # landmarks: on the stored weights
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


# ---------------------------------------------------------------------------------------------------------
# Weak components of the search graph (`components.bin`, WP1.2): a trip whose start edges and target edges lie
# in different weakly connected components has no route, and the router says so before it searches. Without
# this a trip from or to a small road island searched until the whole main component (or the bound graph) was
# exhausted. The search graph's nodes are edges and ghost slots; its links are exactly the moves the search
# makes: a turn (slot -> local edge, `arc_off`/`arc_out`) and an edge's arrival at its head slot (`dst_tile`,
# `dst_slot`, in its own tile or as a ghost of the next tile). Every route is a chain of such links, so it
# never joins two components: the test is exact. Links whose cost is infinite are kept (coarser, still exact).
#
# Format: one checked columnar blob (`encode_tile`). The largest component (by edges) is component 0. Per tile
# `default` is the component of the tile's largest local part, and `off`/`edge`/`comp` list (sorted by edge)
# the other edges whose component differs from `default`. On a road network that is a few bytes per island
# edge, so the whole table is held in memory.
# ---------------------------------------------------------------------------------------------------------

COMPONENTS_FILE = 'components.bin'


def _tile_components(tile):
    """Local weak components of one package tile's search graph, compactly: (edges, label count, edge count per
    label, the label most edges have, (edge, label) of the other edges, labels of the ghost slots, exits).
    `exits` holds (local label, head tile, head slot) of every edge that leaves the tile."""
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components
    c = tile.c
    n_edges, n_slots = int(tile.n_edges), int(tile.n_edges + tile.n_ghosts)
    off = np.asarray(c['arc_off'], dtype=np.int64)
    tails = np.repeat(np.arange(n_slots, dtype=np.int64), np.diff(off))
    heads_tile = np.asarray(c['dst_tile'], dtype=np.int64)
    heads_slot = np.asarray(c['dst_slot'], dtype=np.int64)
    linked = heads_slot != NONE32
    inner = linked & (heads_tile == tile.id)
    rows = np.concatenate((tails, np.flatnonzero(inner)))
    cols = np.concatenate((np.asarray(c['arc_out'], dtype=np.int64), heads_slot[inner]))
    if n_slots:
        graph = coo_matrix((np.ones(len(rows), dtype=np.int8), (rows, cols)), shape=(n_slots, n_slots)).tocsr()
        n_labels, labels = connected_components(graph, directed=True, connection='weak')
    else:
        n_labels, labels = 0, np.zeros(0, dtype=np.int64)
    labels = labels.astype(np.uint32)
    sizes = np.bincount(labels[:n_edges], minlength=n_labels).astype(np.int64)
    major = int(np.argmax(sizes)) if n_edges else 0
    other = np.flatnonzero(labels[:n_edges] != major).astype(np.uint32)
    out = np.flatnonzero(linked & ~inner)
    exits = (labels[out], heads_tile[out].astype(np.uint32), heads_slot[out].astype(np.uint32))
    return (n_edges, int(n_labels), sizes, major, other, labels[other], labels[n_edges:].copy(), exits)


def _components_blob(parts):
    """`components.bin` from every tile's `_tile_components` (tile order). Deterministic."""
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components
    n_tiles = len(parts)
    edges_of = np.array([part[0] for part in parts], dtype=np.int64)
    base = np.concatenate(([0], np.cumsum([part[1] for part in parts]))).astype(np.int64)
    total = int(base[-1])
    rows, cols = [np.arange(total, dtype=np.int64)], [np.arange(total, dtype=np.int64)]
    for tile, part in enumerate(parts):
        lab, head, slot = part[7]
        if not len(lab):
            continue
        rows.append(base[tile] + lab.astype(np.int64))
        target = np.empty(len(lab), dtype=np.int64)
        for h in np.unique(head).tolist():  # a head slot is a ghost of tile h: its label is a ghost label
            sel = head == h
            ghost = slot[sel].astype(np.int64) - edges_of[h]
            if h >= n_tiles or np.any(ghost < 0) or np.any(ghost >= len(parts[h][6])):
                raise TileIntegrityError(f'tile {tile}: an exit does not arrive at a ghost slot of tile {h}')
            target[sel] = base[h] + parts[h][6][ghost]
        cols.append(target)
    rows, cols = np.concatenate(rows), np.concatenate(cols)
    graph = coo_matrix((np.ones(len(rows), dtype=np.int8), (rows, cols)), shape=(total, total)).tocsr()
    n_comp, comp_of = connected_components(graph, directed=True, connection='weak')
    sizes = np.concatenate([part[2] for part in parts]) if total else np.zeros(0, dtype=np.int64)
    edge_counts = np.bincount(comp_of, weights=sizes, minlength=n_comp).astype(np.int64) if total else sizes
    # the largest component (by edges) becomes 0; the others keep their (deterministic) order after it
    giant = int(np.argmax(edge_counts)) if n_comp else 0
    order = np.arange(n_comp, dtype=np.int64)
    order[giant], order[:giant] = 0, order[:giant] + 1
    comp_of = order[comp_of]
    default = np.zeros(n_tiles, dtype=np.uint32)
    off = np.zeros(n_tiles + 1, dtype=np.uint64)
    edges, comps = [], []
    for tile, (n_edges, _, _, major, other, other_lab, _, _) in enumerate(parts):
        listed = 0
        if n_edges:
            default[tile] = comp_of[base[tile] + major]
            comp = comp_of[base[tile] + other_lab.astype(np.int64)]
            keep = comp != default[tile]
            edges.append(other[keep].astype(np.uint32))
            comps.append(comp[keep].astype(np.uint32))
            listed = int(keep.sum())
        off[tile + 1] = off[tile] + listed
    edges = np.concatenate(edges) if edges else np.zeros(0, dtype=np.uint32)
    comps = np.concatenate(comps) if comps else np.zeros(0, dtype=np.uint32)
    header = dict(kind='components', tiles=n_tiles, components=int(n_comp),
                  giant_edges=int(edge_counts[giant]) if n_comp else 0, listed_edges=int(len(edges)))
    return encode_tile(header, dict(default=default, off=off, edge=edges, comp=comps))


def _write_components(directory, index, parts, stats):
    (directory / COMPONENTS_FILE).unlink(missing_ok=True)
    index.pop('components', None)
    blob = _components_blob(parts)
    (directory / COMPONENTS_FILE).write_bytes(blob)
    index['components'] = [len(blob), sha256_bytes(blob)]
    header = decode_tile(blob)[0]
    stats.update(components=header['components'], component_listed_edges=header['listed_edges'],
                 component_bytes=len(blob))


def _components_task(task):
    root, owner = task
    return _tile_components(_worker_store(root).load(owner))


def prepare_components(store, directory, params=None, *, workers=1, log=None):
    """(Re)compute only `components.bin` of an existing sidecar from the package tiles (offline; no router may
    have the sidecar open). Every tile is read once. Returns the statistics."""
    params = params or Params.load()
    directory = Path(directory)
    index = _read_index(store, directory, params)
    stats = {}
    if workers > 1:
        pool = _pool(workers)
        try:
            parts = list(_ordered(pool, _components_task,
                                  ((str(store.root), owner) for owner in range(store.n_tiles)), workers))
        finally:
            pool.shutdown(cancel_futures=True)
    else:
        parts = []
        for owner in range(store.n_tiles):
            parts.append(_tile_components(store.load(owner)))
            if log and (owner + 1) % 200 == 0:
                log(f'components: {owner + 1}/{store.n_tiles}')
    _write_components(directory, index, parts, stats)
    _publish_index(directory, index)
    return stats


class _Components:
    """The loaded `components.bin`: the weak component of any (tile, local edge), O(log) per lookup."""

    def __init__(self, blob, n_tiles):
        header, columns = decode_tile(blob)
        default, off = columns.get('default'), columns.get('off')
        edge, comp = columns.get('edge'), columns.get('comp')
        if (header.get('kind') != 'components' or header.get('tiles') != n_tiles or default is None
                or off is None or edge is None or comp is None or default.shape != (n_tiles,)
                or off.shape != (n_tiles + 1,) or int(off[0]) != 0 or int(off[-1]) != len(edge)
                or len(edge) != len(comp) or np.any(np.diff(off.astype(np.int64)) < 0)):
            raise TileIntegrityError('invalid weak component table')
        # copies: the blob is dropped (the table is a few bytes per island edge)
        self.default = default.astype(np.uint32)
        self.off = off.astype(np.int64)
        self.edge = edge.astype(np.uint32)
        self.comp = comp.astype(np.uint32)
        self.count = int(header['components'])
        self.nbytes = self.default.nbytes + self.off.nbytes + self.edge.nbytes + self.comp.nbytes

    def of(self, tile, local):
        a, b = int(self.off[tile]), int(self.off[tile + 1])
        if a != b:
            i = a + int(np.searchsorted(self.edge[a:b], local))
            if i < b and int(self.edge[i]) == local:
                return int(self.comp[i])
        return int(self.default[tile])

    def disjoint(self, sources, targets):
        """True when no (tile, local) of `sources` shares a component with one of `targets`: no route."""
        if not sources or not targets:
            return False
        return not ({self.of(t, l) for t, l in sources} & {self.of(t, l) for t, l in targets})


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
    directory, owner, entry, ids, params, compact_pages = task
    w = _WORKER
    columns = _page_columns(directory, owner, entry, compact_pages)
    return _overlay_tile(columns, owner, ids, w['sizes'], w['bases'], w['lookup'], params)


def _overlay_init(sizes, bases, lookup):
    _WORKER.update(sizes=sizes, bases=bases, lookup=lookup)


def _overlay_setup(store, groups, limits, stats):
    """Global group ids (shifts `groups` in place) and the arrays every tile task needs, or None when the group
    count is above the limits (`stats['bounds_skipped']` says why)."""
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
    return dict(limits=limits, sizes=sizes, bases=bases, owners=owners, lookup=np.concatenate(groups),
                rows=[], cols=[], values=[], n_values=0)


def _overlay_add(acc, parts, stats):
    """Add one tile's bound arcs (tile order). False once there are more than `max_arcs` (bounds skipped)."""
    for v, r, c in parts:
        acc['values'].append(v)
        acc['rows'].append(r)
        acc['cols'].append(c)
        acc['n_values'] += len(v)
    if acc['n_values'] > acc['limits']['max_arcs']:
        stats['bounds_skipped'] = f'more than max_arcs {acc["limits"]["max_arcs"]} group arcs'
        return False
    return True


def _overlay_finish(acc, stats):
    stats['bound_arcs'] = acc['n_values']
    cat = (lambda parts, dtype: np.concatenate(parts).astype(dtype) if parts else np.zeros(0, dtype))
    from scipy.sparse import csr_matrix
    owners = acc['owners']
    reverse = csr_matrix((cat(acc['values'], np.float64), (cat(acc['rows'], np.int64), cat(acc['cols'], np.int64))),
                         shape=(len(owners), len(owners)))
    return encode_tile({}, dict(owners=np.array(owners, dtype=np.int32), lookup=acc['lookup'], sizes=acc['sizes'],
                                data=reverse.data, indices=reverse.indices, indptr=reverse.indptr))


def _overlay(store, groups, directory, params, pages, stats, limits=None, workers=1, log=None, compact_pages=False):
    """Collapse nearby entrances within a tile for a relaxed, directed lower bound only. Reads v1 pages, or v2
    pages and their detail blocks (`compact_pages`): the same columns, so the same bound graph."""
    acc = _overlay_setup(store, groups, limits, stats)
    if acc is None:
        return None
    sizes, bases, lookup = acc['sizes'], acc['bases'], acc['lookup']
    todo = [owner for owner, ids in enumerate(groups) if len(ids)]
    if workers > 1:
        pool = _pool(workers, _overlay_init, (sizes, bases, lookup))
        results = _ordered(pool, _overlay_task,
                           ((str(directory), owner, pages[owner], groups[owner], params, compact_pages)
                            for owner in todo), workers)
    else:
        pool = None
        stream = _PageSource(directory, pages, compact_pages)
        results = (_overlay_tile(stream.columns(owner), owner, groups[owner], sizes, bases, lookup, params)
                   for owner in todo)
    try:
        for done, (owner, parts) in enumerate(zip(todo, results), start=1):
            stats['page_reads'] += 1
            stats['page_bytes_read'] += pages[owner][1]
            if not _overlay_add(acc, parts, stats):
                return None
            if log and done % 200 == 0:
                log(f'bounds: {done}/{len(todo)} tiles, {acc["n_values"]} arcs')
    finally:
        if pool is not None:
            pool.shutdown(cancel_futures=True)
        else:
            stream.close()
    return _overlay_finish(acc, stats)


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
    directory, owner, entry, counts, params, library, compact_pages = task
    columns = _page_columns(directory, owner, entry, compact_pages)
    return _transit_out(_transit_blobs(_transit_lib(library), _traffic_hull(params), _vec(params.class_weight), columns,
                                       counts, owner, params), owner, library, compact_pages)


def _transit_out(blobs, owner, library, compact_pages):
    """v1 (core, unpack) chunks as built, or for a compact sidecar their v2 form (unpack blocks, core chunk) made
    with the blocks at offset 0 (`compact.TransitV2Writer` moves them): what `convert_sidecar` makes of them."""
    if blobs is None or not compact_pages:
        return blobs
    return compact.compact_transit(*blobs, owner, 0, compact.unpack_library(library))


def _transit_writer(directory, compact_pages):
    return (compact.TransitV2Writer(directory / 'transit.bin', _core_format(compact_pages)) if compact_pages
            else _TransitWriter(directory))


def _core_format(compact_pages):
    """The search core format of a compact sidecar: `compact_pages=3` writes v3 cores, True (or 2) v2."""
    return 3 if compact_pages == 3 else 2


def _close_transit(writer, stats):
    if isinstance(writer, _TransitWriter):
        return writer.close(stats)
    writer.close()
    st = writer.stats
    stats.update(transit_tiles=st['transit_tiles'], transit_core_bytes=st['cores_v3' if writer.core_format == 3
                                                                           else 'cores_v2'],
                 transit_unpack_bytes=st['unpack_block_bytes'], unpack_blocks=st['unpack_blocks'],
                 static_cores=st['static_cores'])
    return writer.entries


class _TransitWriter:
    """Appends each tile's (core, unpack) chunks to `transit.bin` in tile order and keeps their index entries."""

    def __init__(self, directory):
        self.out = (directory / 'transit.bin').open('xb')
        self.entries = []
        self.core_bytes = self.unpack_bytes = self.built_tiles = 0

    def add(self, blobs):
        if blobs is None:
            self.entries.append(None)
            return
        core_blob, unpack_blob = blobs
        out = self.out
        core_entry = [out.tell(), len(core_blob), sha256_bytes(core_blob)]
        out.write(core_blob)
        unpack_entry = [out.tell(), len(unpack_blob), sha256_bytes(unpack_blob)]
        out.write(unpack_blob)
        self.entries.append([core_entry, unpack_entry])
        self.core_bytes += len(core_blob)
        self.unpack_bytes += len(unpack_blob)
        self.built_tiles += 1

    def close(self, stats):
        self.out.close()
        stats['transit_tiles'] = self.built_tiles
        stats['transit_core_bytes'] = self.core_bytes
        stats['transit_unpack_bytes'] = self.unpack_bytes
        return self.entries


def _build_transit_cores(store, directory, params, pages, stats, library=None, log=None, workers=1,
                         compact_pages=False):
    """Build exact traffic-invariant affine transit cores (search chunk + unpack chunk) per tile."""
    if workers > 1:
        pool = _pool(workers)
        results = _ordered(pool, _transit_task, ((str(directory), owner, pages[owner], store.tiles[owner], params,
                                                  library, compact_pages) for owner in range(store.n_tiles)), workers)
    else:
        pool = None
        lib, hull, cw_vec = _transit_lib(library), _traffic_hull(params), _vec(params.class_weight)
        stream = _PageSource(directory, pages, compact_pages)
        results = (_transit_out(_transit_blobs(lib, hull, cw_vec, stream.columns(owner), store.tiles[owner], owner,
                                               params), owner, library, compact_pages)
                   for owner in range(store.n_tiles))
    writer = _transit_writer(directory, compact_pages)
    try:
        for owner, blobs in enumerate(results):
            stats['page_reads'] += 1
            stats['page_bytes_read'] += pages[owner][1]
            writer.add(blobs)
            del blobs
            if log and (owner + 1) % 100 == 0:
                log(f'transit: {owner + 1}/{store.n_tiles}')
    finally:
        entries = _close_transit(writer, stats)
        if pool is not None:
            pool.shutdown(cancel_futures=True)
        else:
            stream.close()
    return entries


def _bounds_transit_tile(columns, owner, ids, counts, params, library, sizes, bases, lookup, compact_pages=False):
    parts = _overlay_tile(columns, owner, ids, sizes, bases, lookup, params) if ids is not None else None
    blobs = _transit_blobs(_transit_lib(library), _traffic_hull(params), _vec(params.class_weight), columns, counts,
                           owner, params)
    return parts, _transit_out(blobs, owner, library, compact_pages)


def _bounds_transit_task(task):
    directory, owner, entry, ids, counts, params, library, compact_pages = task
    w = _WORKER
    columns = _page_columns(directory, owner, entry, compact_pages)
    return _bounds_transit_tile(columns, owner, ids, counts, params, library, w['sizes'], w['bases'], w['lookup'],
                                compact_pages)


def _overlay_and_transit(store, groups, directory, params, pages, stats, limits=None, library=None, workers=1,
                         log=None, compact_pages=False):
    """`_overlay` and `_build_transit_cores` in one pass over `pages.bin` (WP4.1): each page is read and
    checked once for both. Returns (bounds blob or None, transit entries); the files are byte-identical to the
    two passes."""
    acc = _overlay_setup(store, groups, limits, stats)
    if acc is None:
        return None, _build_transit_cores(store, directory, params, pages, stats, library, log=log, workers=workers,
                                          compact_pages=compact_pages)
    sizes, bases, lookup = acc['sizes'], acc['bases'], acc['lookup']
    tasks = ((owner, groups[owner] if len(groups[owner]) else None) for owner in range(store.n_tiles))
    if workers > 1:
        pool = _pool(workers, _overlay_init, (sizes, bases, lookup))
        results = _ordered(pool, _bounds_transit_task,
                           ((str(directory), owner, pages[owner], ids, store.tiles[owner], params, library,
                             compact_pages) for owner, ids in tasks), workers)
    else:
        pool = None
        stream = _PageSource(directory, pages, compact_pages)
        results = (_bounds_transit_tile(stream.columns(owner), owner, ids, store.tiles[owner], params,
                                        library, sizes, bases, lookup, compact_pages) for owner, ids in tasks)
    writer = _transit_writer(directory, compact_pages)
    bounds_alive = True
    try:
        for owner, (parts, blobs) in enumerate(results):
            stats['page_reads'] += 1
            stats['page_bytes_read'] += pages[owner][1]
            if bounds_alive and parts is not None and not _overlay_add(acc, parts, stats):
                bounds_alive = False
                acc = None  # over max_arcs: no bound graph (as `_overlay`); transit cores go on
            writer.add(blobs)
            del parts, blobs
            if log and (owner + 1) % 100 == 0:
                log(f'bounds + transit: {owner + 1}/{store.n_tiles}'
                    + (f', {acc["n_values"]} bound arcs' if bounds_alive else ''))
    finally:
        entries = _close_transit(writer, stats)
        if pool is not None:
            pool.shutdown(cancel_futures=True)
        else:
            stream.close()
    return (_overlay_finish(acc, stats) if bounds_alive else None), entries


def _identity(store, params):
    return dict(format=compact.FORMAT_V1, package=store.manifest['manifest_hash'], params=asdict(params))


def _identity_matches(index, store, params):
    """A v1 or a compact (v2, v3) sidecar of this package and parameters."""
    wanted = _identity(store, params)
    return (index.get('format') in (compact.FORMAT_V1, compact.FORMAT_V2, compact.FORMAT_V3)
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


class EntryTable:
    """A sidecar index list of `[offset, size, sha256 hex]` entries, held as arrays (48 bytes an entry instead of
    ~260 for the parsed JSON lists; review 2 WP-C). Reads back as the list did: `table[i]` is
    `(offset, size, hex digest)`; `len`, iteration and negative indices work."""

    __slots__ = ('offset', 'size', 'sha')

    def __init__(self, entries):
        n = len(entries)
        self.offset = np.empty(n, dtype=np.uint64)
        self.size = np.empty(n, dtype=np.uint64)
        self.sha = np.empty((n, 32), dtype=np.uint8)
        for i, (offset, size, digest) in enumerate(entries):
            self.offset[i], self.size[i] = offset, size
            self.sha[i] = np.frombuffer(bytes.fromhex(digest), dtype=np.uint8)

    def __len__(self):
        return len(self.offset)

    def __getitem__(self, i):
        return int(self.offset[i]), int(self.size[i]), self.sha[i].tobytes().hex()

    def __iter__(self):
        for i in range(len(self.offset)):
            yield self[i]

    @property
    def ledger_nbytes(self):
        return self.offset.nbytes + self.size.nbytes + self.sha.nbytes


class TransitTable:
    """A compact sidecar's transit index (`[[core offset, size, sha256 hex], [first block byte, block bytes]]` or
    None per tile) as arrays; reads back as the list did (`table[t]`)."""

    __slots__ = ('core', 'first', 'total', 'present')

    def __init__(self, entries):
        n = len(entries)
        self.present = np.array([pair is not None for pair in entries], dtype=bool)
        self.core = EntryTable([pair[0] if pair is not None else (0, 0, '00' * 32) for pair in entries])
        self.first = np.zeros(n, dtype=np.uint64)
        self.total = np.zeros(n, dtype=np.uint64)
        for t, pair in enumerate(entries):
            if pair is not None:
                if len(pair[1]) != 2:
                    raise TypeError('not a compact transit entry')
                self.first[t], self.total[t] = pair[1]

    def __len__(self):
        return len(self.present)

    def __getitem__(self, t):
        if not self.present[t]:
            return None
        return self.core[t], (int(self.first[t]), int(self.total[t]))

    def __iter__(self):
        for t in range(len(self.present)):
            yield self[t]

    @property
    def ledger_nbytes(self):
        return self.core.ledger_nbytes + self.first.nbytes + self.total.nbytes + self.present.nbytes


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


class _PageSource:
    """The v1 search columns of each page of a sidecar being prepared: read from v1 `pages.bin`, or rebuilt from a
    v2 page and its detail blocks (`compact.expand_page`). Every read is checked against the index."""

    def __init__(self, directory, pages, compact_pages=False):
        directory = Path(directory)
        self.pages = pages
        self.compact = bool(compact_pages)
        self.stream = BoundedReader(directory / 'pages.bin')
        self.details = BoundedReader(directory / 'details.bin') if self.compact else None

    def columns(self, owner):
        if not self.compact:
            return _columns(self.stream, owner, self.pages)
        offset, size, digest = self.pages[owner]
        self.stream.seek(offset)
        data = self.stream.read(size)
        if len(data) != size or sha256_bytes(data) != digest:
            raise TileIntegrityError(f'native page {owner}: SHA-256 does not match the index')

        def read(at, n):
            self.details.seek(at)
            got = self.details.read(n)
            if len(got) != n:
                raise TileIntegrityError(f'native page {owner}: details.bin is too short')
            return got
        return compact.expand_page(data, read, owner)

    def close(self):
        self.stream.close()
        if self.details is not None:
            self.details.close()


def _page_columns(directory, owner, entry, compact_pages=False):
    source = _PageSource(directory, {owner: entry}, compact_pages)
    try:
        return source.columns(owner)
    finally:
        source.close()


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


def _tile_parts(store, owner, params, fine_bounds, cell_deg, snap_index, want_groups, want_components=False,
                detail_base=None):
    """(page, snap parts, bound groups, component parts) of one tile; the page is the v1 blob, or with
    `detail_base` (compact sidecar) the pair (v2 page, its detail blocks at that offset) `convert_sidecar` makes."""
    tile = store.load(owner)
    snap = snap_page_parts(tile) if snap_index else None
    groups = _groups(tile, fine_bounds, cell_deg) if want_groups else None
    parts = _tile_components(tile) if want_components else None
    page = _encode(tile, params)
    if detail_base is not None:
        page = compact.compact_page(page, owner, detail_base)
    return page, snap, groups, parts


def _tile_parts_task(task):
    root, owner, *rest = task
    return _tile_parts(_worker_store(root), owner, *rest)


def prepare_pages(store, directory, params=None, *, fine_bounds=False, snap_index=False,
                  transit_core=False, library=None, bounds_cell_deg=None, bounds_limits=None, workers=1, log=None,
                  landmarks=LANDMARKS, components=True, compact_pages=False):
    """Write a new immutable sidecar directory, publishing its index last.

    With `components` (default) it also writes `components.bin`, the weak components of the search graph:
    a trip between two components fails before it searches (see `_tile_components`).

    The optional lower-bound graph groups each tile's incoming ghosts by geographic cells of 0.01 degree
    (0.005 with `fine_bounds`) and is skipped above `BOUND_LIMITS`. For multi-state packages pass a coarser
    `bounds_cell_deg` (for example 0.05) and higher `bounds_limits`; `stats` reports the group and arc counts
    and why a bound graph was skipped. The cells only change how tight the (always valid) bound is.

    `workers > 1` spreads the per-tile work over that many processes (each opens the package itself, so
    `store` must be an unmodified package on disk). Files are written in tile order: the sidecar is
    byte-identical to `workers=1`.

    `compact_pages=True` writes the compact (v2) sidecar directly, without the v1 pages and transit chunks: the
    files are byte-identical to `prepare_pages(...)` followed by `compact.convert_sidecar` (pages and detail blocks
    are compacted per tile; bounds and transit cores read the v2 pages back through `compact.expand_page`).
    `compact_pages=3` writes v3 search cores (`convert_sidecar(..., core_format=3)`)."""
    params = params or Params.load()
    store.check_params(params)
    if not store.check_tiles:
        raise ValueError('page preparation requires checked source tiles')
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=False)
    index = _identity(store, params)
    index['validity'] = validity_key(store, params)
    index['pages'] = []
    bases = compact.detail_bases(store) if compact_pages else None
    groups = [] if _bounds_wanted(store, bounds_limits) else None
    if snap_index:
        index[SNAP_INDEX_KEY] = []
    args = (params, fine_bounds, bounds_cell_deg, snap_index, groups is not None, bool(components))
    component_parts = [] if components else None
    pool = _pool(workers) if workers > 1 else None
    if pool is not None:
        parts = _ordered(pool, _tile_parts_task, ((str(store.root), owner, *args, bases and bases[owner])
                                                  for owner in range(store.n_tiles)), workers)
    else:
        parts = (_tile_parts(store, owner, *args, bases and bases[owner]) for owner in range(store.n_tiles))
    snap_file = (directory / 'snap.bin').open('xb') if snap_index else nullcontext()
    details_file = (directory / 'details.bin').open('xb') if compact_pages else nullcontext()
    try:
        with snap_file as blocks, details_file as details_out, (directory / 'pages.bin').open('xb') as stream:
            for owner, (data, snap, tile_groups, tile_parts) in enumerate(parts):
                if component_parts is not None:
                    component_parts.append(tile_parts)
                if blocks is not None:
                    index[SNAP_INDEX_KEY].append(write_snap_parts(owner, *snap, blocks))
                if groups is not None:
                    groups.append(tile_groups)
                if details_out is not None:
                    data, details = data
                    if details_out.tell() != bases[owner]:
                        raise TileIntegrityError(f'native page {owner}: edge count does not match the package')
                    details_out.write(details)
                    del details
                index['pages'].append([stream.tell(), len(data), sha256_bytes(data)])
                stream.write(data)
                del data, snap
                if log and (owner + 1) % 100 == 0:
                    log(f'pages: {owner + 1}/{store.n_tiles}')
    finally:
        if pool is not None:
            pool.shutdown(cancel_futures=True)
    stats = dict(page_reads=0, page_bytes_read=0)
    if component_parts is not None:
        _write_components(directory, index, component_parts, stats)
        del component_parts
    transit_entries = None
    if groups is None:
        stats['bounds_skipped'] = 'tile or ghost count above limits'
    else:
        if transit_core:  # one read of every page for both (WP4.1); same files as two passes
            overlay, transit_entries = _overlay_and_transit(store, groups, directory, params, index['pages'], stats,
                                                            bounds_limits, library, workers, log,
                                                            compact_pages=compact_pages)
        else:
            overlay = _overlay(store, groups, directory, params, index['pages'], stats, bounds_limits, workers, log,
                               compact_pages)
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
        if transit_entries is None:
            transit_entries = _build_transit_cores(store, directory, params, index['pages'], stats, library, log=log,
                                                   workers=workers, compact_pages=compact_pages)
        index[compact.TRANSIT_KEYS[_core_format(compact_pages)] if compact_pages else 'transit_core_v1'] = \
            transit_entries
    if compact_pages:  # the index `convert_sidecar` writes for the v1 sidecar
        index.update(format=compact.FORMAT_V3 if _core_format(compact_pages) == 3 else compact.FORMAT_V2, details=bases[-1] + 16 * int(store.tiles[-1]['edges'])
                     if store.n_tiles else 0, detail_edges=compact.DETAIL_EDGES)
    index['manifest_hash'] = manifest_hash(index)
    (directory / 'index.json').write_text(json.dumps(index, sort_keys=True))
    return stats


def prepare_bounds(store, directory, params=None, *, cell_deg, limits=None, workers=1, log=None,
                   landmarks=LANDMARKS, library=None, major_cell_deg=None, traffic=True):
    """Recompute only the lower-bound graph of an existing sidecar, v1 or compact v2 / v3 (offline; no router may have
    the sidecar open). Pages, snap blocks and transit cores are untouched; the index is re-hashed and replaced
    atomically. Returns the statistics.

    The bound arcs come from the transit cores (`bounds_prep`; a tile without a core uses its page), so this
    reads the package tiles (for the ghost positions) and the search cores, not the pages. `major_cell_deg`
    gives motorway and trunk ghosts groups of their own on that grid; `traffic` adds the traffic deltas that
    tighten the bound at traffic minutes. Both only change how tight the (always valid) bound is."""
    from . import bounds_prep
    params = params or Params.load()
    directory = Path(directory)
    index = _read_index(store, directory, params)
    stats = dict(page_reads=0, page_bytes_read=0)
    for key in ('bounds', 'bounds_cell_deg', 'bounds_grouping', 'landmarks'):
        index.pop(key, None)
    (directory / 'bounds.bin').unlink(missing_ok=True)
    (directory / 'landmarks.bin').unlink(missing_ok=True)
    if _bounds_wanted(store, limits):
        overlay = bounds_prep.prepare_bounds(store, directory, params, index, cell_deg=cell_deg,
                                             major_cell_deg=major_cell_deg, traffic=traffic, limits=limits,
                                             workers=workers, log=log, stats=stats)
        stats['page_reads'] = stats.get('bound_page_tiles', 0)
        if overlay:
            (directory / 'bounds.bin').write_bytes(overlay)
            index['bounds'] = [len(overlay), sha256_bytes(overlay)]
            index['bounds_cell_deg'] = cell_deg
            index['bounds_grouping'] = dict(cell_deg=cell_deg, major_cell_deg=major_cell_deg,
                                            major_max_class=bounds_prep.MAJOR_MAX_CLASS if major_cell_deg else None,
                                            traffic=bool(traffic), source='transit-core')
            stats['bound_file_bytes'] = len(overlay)
            _write_landmarks(directory, index, overlay, landmarks, library, stats)
    else:
        stats['bounds_skipped'] = 'tile or ghost count above limits'
    _publish_index(directory, index)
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


def _digests(index):
    """What two `QueryPages` must agree on to share loaded state: the sidecar files' (size, digest)."""
    return tuple((key, tuple(index[key])) for key in ('bounds', 'landmarks', 'components') if key in index) + (
        ('manifest_hash', index.get('manifest_hash')),)


class _ChunkCtx(ct.Structure):
    """One `QueryPages`' counters and in/out fields for the native chunk store (`native/src/chunks.rs`,
    `ChunkCtx`)."""
    _fields_ = [(name, ct.c_uint64) for name in (
        'hits', 'reads', 'bytes', 'evictions', 'detail_hits', 'detail_reads', 'detail_bytes', 'duplicates',
        'drops', 'transient', 'own_weighted')] + [
        ('force', ct.c_uint32), ('need_kind', ct.c_uint32), ('need_bytes', ct.c_uint64), ('need_tile', ct.c_uint32),
        ('err', ct.c_uint32), ('err_kind', ct.c_uint32), ('err_tile', ct.c_uint32), ('err_block', ct.c_uint32),
        ('_pad', ct.c_uint32)]


#: Statuses of the chunk store's calls (besides the kernel's).
CHUNK_ERROR = -5
NEED_ROOM = -8
_CHUNK_API = ('opennav_chunks_open_v1', 'opennav_chunks_free_v1', 'opennav_chunks_set_budget_v1',
              'opennav_chunks_publish_v1', 'opennav_chunks_tick_v1', 'opennav_chunks_evict_v1', 'opennav_chunks_trim_v1',
              'opennav_chunks_state_v1', 'opennav_tiles_v2_run_store_v1', 'opennav_chunks_unpack_v1',
              'opennav_chunks_details_v1')
#: `opennav_chunks_state_v1`, in order.
CHUNK_STATE = ('resident', 'entries', 'oldest', 'budget', 'duplicates', 'cores', 'unpack_blocks', 'detail_blocks',
               'evictions', 'index_bytes')


def native_chunks_enabled(library):
    """Whether compact sidecars use the native chunk store (`OPENNAV_NATIVE_CHUNKS`, default on, when the
    library has it). Off: the Python readers (v2 cores only; v3 cores need the store)."""
    if os.environ.get('OPENNAV_NATIVE_CHUNKS', '1').strip() in ('0', 'off', 'no', 'false'):
        return False
    return library is not None and all(hasattr(library, name) for name in _CHUNK_API)


def _declare_chunks(lib):
    if getattr(lib, '_chunks_declared', False):
        return
    u64, p, i32, sz = ct.c_uint64, ct.c_void_p, ct.c_int32, ct.c_size_t
    sigs = {
        'opennav_chunks_open_v1': ([p, sz, p, sz, sz, p, p, p, p, p, ct.c_uint32, u64, ct.c_uint32, i32,
                                    ct.POINTER(ct.c_void_p)], i32),
        'opennav_chunks_free_v1': ([p], None),
        'opennav_chunks_set_budget_v1': ([p, u64], None),
        'opennav_chunks_publish_v1': ([p, u64, i32, u64], u64),
        'opennav_chunks_tick_v1': ([p], u64),
        'opennav_chunks_evict_v1': ([p, p, u64], u64),
        'opennav_chunks_trim_v1': ([p, p, u64], u64),
        'opennav_chunks_state_v1': ([p, p, sz], sz),
        'opennav_tiles_v2_run_store_v1': ([p, p, p, ct.c_double, ct.c_double, p, sz, ct.POINTER(sz), p], i32),
        'opennav_chunks_unpack_v1': ([p, p, p, sz, ct.c_double, ct.c_double, i32, p, p, p, p, p, p, p, sz],
                                     ct.c_int64),
        'opennav_chunks_details_v1': ([p, p, ct.c_uint32, u64, u64, p, p, sz, p, sz, p, p, sz, p], ct.c_int64),
    }
    for name, (args, res) in sigs.items():
        fn = getattr(lib, name)
        fn.argtypes, fn.restype = args, res
    lib._chunks_declared = True


class NativeChunks:
    """The Rust chunk store of a compact sidecar (`native/src/chunks.rs`): search cores, unpack blocks and detail
    blocks, read with `pread`, SHA-256 checked, parsed and kept in one byte-bounded LRU, thread-safe. One per
    `PageCache` (so thread routers that share the cache share it); the cache's budget covers it."""

    def __init__(self, library, directory, transit_entries, core_format, n_tiles, budget, policy):
        _declare_chunks(library)
        self.lib = library
        self.directory = Path(directory)
        n = n_tiles
        core_off = np.zeros(n, dtype=np.uint64)
        core_size = np.zeros(n, dtype=np.uint64)
        core_sha = np.zeros((n, 32), dtype=np.uint8)
        span_first = np.zeros(n, dtype=np.uint64)
        span_total = np.zeros(n, dtype=np.uint64)
        for t, pair in enumerate(transit_entries):
            if pair is None:
                continue
            (offset, size, digest), (first, total) = pair
            core_off[t], core_size[t], span_first[t], span_total[t] = offset, size, first, total
            core_sha[t] = np.frombuffer(bytes.fromhex(digest), dtype=np.uint8)
        self.core_size = core_size
        transit = os.fsencode(self.directory / 'transit.bin')
        details = os.fsencode(self.directory / 'details.bin')
        handle = ct.c_void_p()
        from .fileio import drop_enabled
        rc = library.opennav_chunks_open_v1(transit, len(transit), details, len(details), n, core_off.ctypes.data,
                                            core_size.ctypes.data, core_sha.ctypes.data, span_first.ctypes.data,
                                            span_total.ctypes.data, int(core_format), int(budget),
                                            1 if policy == 'lru' else 0, int(drop_enabled()), ct.byref(handle))
        if rc != 0 or not handle.value:
            raise TileIntegrityError(f'cannot open the native chunk store (status {rc})')
        self.handle = handle
        self._fin = weakref.finalize(self, library.opennav_chunks_free_v1, handle)

    def state(self):
        out = (ct.c_uint64 * len(CHUNK_STATE))()
        self.lib.opennav_chunks_state_v1(self.handle, out, len(out))
        return dict(zip(CHUNK_STATE, out))

    @property
    def resident(self):
        out = ct.c_uint64()
        self.lib.opennav_chunks_state_v1(self.handle, ct.byref(out), 1)
        return out.value

    def oldest(self):
        out = (ct.c_uint64 * 3)()
        self.lib.opennav_chunks_state_v1(self.handle, out, 3)
        return out[2] if out[1] else None


def chunk_error(ctx):
    """The `TileIntegrityError` for a CHUNK_ERROR status, worded as the Python readers word it."""
    tile, block = ctx.err_tile, ctx.err_block
    what = {1: f'transit core {tile}', 2: f'transit unpack {tile}: block {block}',
            3: f'native page {tile}: detail block {block}'}.get(ctx.err_kind, f'chunk of tile {tile}')
    reason = {1: 'SHA-256 does not match the index' if ctx.err_kind == 1 else 'does not match',
              2: 'cannot be read', 3: 'invalid chunk', 4: 'outside the tile span'}.get(ctx.err, 'invalid')
    return TileIntegrityError(f'{what}: {reason}')


#: Eviction orders of `PageCache` (`OPENNAV_PAGE_EVICTION`). 'pages-first' (the default, the order before WP2.2):
#: every unpinned decoded page goes before any transit entry, so a hot origin page goes before a cold search core
#: or unpack block (review round 1, WP1.4). 'lru': the least recently used entry of either kind goes first.
#: 'segmented' (opt-in, WP-E): a transit entry used again after its admission moves to a protected segment of at
#: most `SEGMENTED_PROTECTED` of the budget; the least recently used of the unpinned pages and the unprotected
#: transit entries goes first, the protected entries last. Decoded pages are never protected.
#: Measured (docs/multistate-results.md sections 13 and 17): no order reads fewer bytes in every setting (lru and
#: segmented: fewer under the OD schedule on the multi-state package, more on Atlanta G6), so the default is kept.
EVICTION_POLICIES = ('pages-first', 'lru', 'segmented')
#: the orders the native chunk store (`NativeChunks`) implements; 'segmented' uses the Python readers
NATIVE_POLICIES = ('pages-first', 'lru')
SEGMENTED_PROTECTED = 0.8


def _eviction_policy(policy=None):
    policy = policy or os.environ.get('OPENNAV_PAGE_EVICTION', '').strip().lower() or 'pages-first'
    if policy not in EVICTION_POLICIES:
        raise ValueError(f'OPENNAV_PAGE_EVICTION must be one of {EVICTION_POLICIES}, not {policy!r}')
    return policy


class PageCache:
    """Decoded pages and transit pieces (search cores, v1 unpack chunks, detail and unpack blocks) kept between
    queries under one byte budget: one per router, or one shared by a router and its thread routers
    (`NativeTileRouter.thread_router(shared_cache=True)`, WP2.2), so N threads hold one budget, not N.

    The budget covers this cache plus the query-local bytes of every live query on it (`queries`: weighted
    pages, and decoded pages a query holds that the cache no longer does). A query's pages are pinned: no
    thread evicts them while that query runs.

    Threads: every read or change of the LRUs, the byte counts, the live queries' pages and the users' core
    tables happens under `lock`. File reads, digests and decoding happen outside it (they release the GIL), so
    two threads read different pieces at once. If two threads miss the same piece, both read it and the second
    admission keeps the first copy (`duplicate_reads`). Nothing a native call reads is freed under it: a query
    holds Python references to its pages, cores and blocks, and each user's core table (`QueryPages.core_table`,
    read by `opennav_tiles_v2_run_cores_v1`) is changed only by its own thread, or by another thread while the
    owner is not inside a native call (see `QueryPages.native_cores`)."""

    def __init__(self, budget, policy=None):
        self.lock = threading.RLock()
        self.native = None                  # `NativeChunks` (compact sidecars): transit pieces kept in Rust
        self._budget = int(budget)
        self.policy = _eviction_policy(policy)
        self.decoded = OrderedDict()        # owner -> decoded page columns
        self.transit_cache = OrderedDict()  # (kind, key) -> (size, value); Python readers only
        self.resident = 0                   # bytes of `decoded`
        self._transit_py = 0                # bytes of `transit_cache`
        self._duplicates_py = 0
        self._clock = 0
        self._used = {}                     # lru/segmented: ('page', owner) or a transit key -> last use
        self._probation = OrderedDict()     # segmented: transit keys not used since admission, oldest first
        self._protected = OrderedDict()     # segmented: transit keys used again, oldest first
        self._protected_bytes = 0
        self.users = weakref.WeakSet()      # QueryPages on this cache (each with its own core table)
        self.queries = []                   # live `_QueryCache`s of every user
        self.ledger_key = ('page_cache', id(self))

    @property
    def budget(self):
        return self._budget

    @budget.setter
    def budget(self, value):
        self._budget = int(value)
        if self.native is not None:
            self.native.lib.opennav_chunks_set_budget_v1(self.native.handle, max(0, self._budget))

    @property
    def transit_resident(self):
        """Bytes of transit pieces: the Python LRU's, plus the native chunk store's."""
        return self._transit_py + (self.native.resident if self.native is not None else 0)

    @transit_resident.setter
    def transit_resident(self, value):
        self._transit_py = value - (self.native.resident if self.native is not None else 0)

    @property
    def duplicate_reads(self):
        native = self.native.state()['duplicates'] if self.native is not None else 0
        return self._duplicates_py + native

    @duplicate_reads.setter
    def duplicate_reads(self, value):
        self._duplicates_py = value - (self.native.state()['duplicates'] if self.native is not None else 0)

    @property
    def total(self):
        return self.resident + self.transit_resident

    def attach_native(self, native):
        """Keep transit pieces in `native` (a `NativeChunks`) from now on, under this cache's budget."""
        self.native = native
        self.budget = self._budget
        self.publish()

    def publish(self):
        """Tell the native store what of the budget Python holds now (caller holds `lock`): decoded pages, the
        Python LRU and every live query's own bytes; and whether, by the eviction order, a decoded page would go
        before its oldest entry (see `native/src/chunks.rs`)."""
        native = self.native
        if native is None:
            return
        pins, query_bytes = set(), 0
        for query in self.queries:
            pins.update(query.pages)
            query_bytes += query.extra_bytes()
        victim = next((o for o in self.decoded if o not in pins), None) if self.decoded else None
        stamp = self._used.get(('page', victim), 0) if victim is not None and self.policy == 'lru' else 0
        native.lib.opennav_chunks_publish_v1(native.handle, self.resident + self._transit_py + query_bytes,
                                             int(victim is not None), stamp)

    @property
    def shared(self):
        return len(self.users) > 1

    def _stamp(self, key):
        if self.policy != 'pages-first':
            if self.native is not None:  # one clock with the native store's entries ('lru')
                self._used[key] = self.native.lib.opennav_chunks_tick_v1(self.native.handle)
            else:
                self._clock += 1
                self._used[key] = self._clock

    def touch_page(self, owner):
        """Mark decoded page `owner` used now (caller holds `lock`)."""
        self.decoded.move_to_end(owner)
        self._stamp(('page', owner))

    def touch_transit(self, key):
        """Mark transit entry `key` used now (caller holds `lock`); False if it is no longer cached."""
        if key not in self.transit_cache:
            return False
        self.transit_cache.move_to_end(key)
        self._stamp(key)
        if self.policy == 'segmented':
            self._reused(key)
        return True

    def _reused(self, key):
        """'segmented': transit entry `key` was used again: protect it, demoting the oldest protected entries to
        the newest end of probation while the protected bytes exceed their share of the budget."""
        if key in self._protected:
            self._protected.move_to_end(key)
            return
        self._probation.pop(key, None)
        self._protected[key] = None
        self._protected_bytes += self.transit_cache[key][0]
        self._demote(SEGMENTED_PROTECTED * self.budget, keep=1)

    def _demote(self, cap, keep=0):
        """Move the oldest protected entries to the newest end of probation until at most `cap` bytes (and at
        least `keep` entries) stay protected."""
        while self._protected_bytes > cap and len(self._protected) > keep:
            old, _ = self._protected.popitem(last=False)
            self._protected_bytes -= self.transit_cache[old][0]
            self._probation[old] = None
            self._stamp(old)

    def put_page(self, owner, columns, size):
        self.decoded[owner] = columns
        self.resident += size
        self.touch_page(owner)
        self.publish()

    def put_transit(self, key, size, value, by):
        self.transit_cache[key] = (size, value)
        self.transit_resident += size
        self._stamp(key)
        if self.policy == 'segmented':
            self._probation[key] = None
        if key[0] == 'core':
            by.adopt_core(key[1], value)

    def pinned(self, extra=()):
        """Pages no eviction may take: every live query's pages, plus `extra`."""
        out = set(extra)
        for query in self.queries:
            out.update(query.pages)
        return out

    def query_bytes(self):
        """Query-local bytes of every live query (counted against the budget besides the cache)."""
        return sum(query.extra_bytes() for query in self.queries)

    def trim(self, available, by, pinned=()):
        """Evict until the cache holds at most `available` bytes. `by`: the `QueryPages` asking (its own core
        table is updated now; other users' as soon as they are outside native calls)."""
        available = max(0, available)
        if self.native is not None:
            self._trim_native(available, by, pinned)
            return
        if self.total <= available:
            return
        pins = self.pinned(pinned) if self.decoded else ()
        policy = self.policy
        if policy == 'segmented':  # protect at most a share of what the cache may hold now (live queries' bytes
            self._demote(SEGMENTED_PROTECTED * available)   # come out of the same budget)
        while self.total > available:
            victim = next((o for o in self.decoded if o not in pins), None) if self.decoded else None
            if policy == 'segmented':
                key = next(iter(self._probation), None)
                if key is None:
                    key = next(iter(self._protected), None) if victim is None else None
                elif victim is not None and self._used.get(key, 0) >= self._used.get(('page', victim), 0):
                    key = None  # the page was used longer ago than any unprotected transit entry
                if key is not None:
                    victim = None
            elif victim is not None and policy == 'lru' and self.transit_cache:
                key = next(iter(self.transit_cache))
                if self._used.get(key, 0) < self._used.get(('page', victim), 0):
                    victim = None   # the transit entry was used longer ago than any unpinned page
            else:
                key = next(iter(self.transit_cache), None) if victim is None else None
            if victim is not None:
                self.decoded.pop(victim)
                self._used.pop(('page', victim), None)
                self.resident -= by.pages[victim][1]
                by.evictions += 1
            elif key is not None:
                size, value = self.transit_cache.pop(key)
                self._used.pop(key, None)
                if key in self._probation:
                    del self._probation[key]
                elif key in self._protected:
                    del self._protected[key]
                    self._protected_bytes -= size
                if key[0] == 'core':
                    for user in list(self.users):
                        user.drop_core(key[1], value, now=user is by)
                self.transit_resident -= size
                by.transit_evictions += 1
            else:
                break

    def _trim_native(self, available, by, pinned):
        """`trim` with the transit pieces in the native store: the same order (unpinned decoded pages first, or
        whichever of the oldest page and the store's oldest entry was used longer ago under 'lru')."""
        native, lib = self.native, self.native.lib
        ctx = getattr(by, '_ctx', None)
        ctx_ref = ct.addressof(ctx) if ctx is not None else None
        held = native.resident
        if self.resident + self._transit_py + held <= available:
            return
        pins = self.pinned(pinned) if self.decoded else ()
        lru = self.policy == 'lru'
        try:
            while self.resident + self._transit_py + held > available:
                victim = next((o for o in self.decoded if o not in pins), None) if self.decoded else None
                if victim is not None and lru and held:
                    freed = lib.opennav_chunks_evict_v1(native.handle, ctx_ref, self._used.get(('page', victim), 0))
                    if freed:  # the store's oldest entry was used before the oldest unpinned page
                        held -= freed
                        continue
                if victim is not None:
                    self.decoded.pop(victim)
                    self._used.pop(('page', victim), None)
                    self.resident -= by.pages[victim][1]
                    by.evictions += 1
                elif held:
                    target = max(0, available - self.resident - self._transit_py)
                    held = lib.opennav_chunks_trim_v1(native.handle, ctx_ref, target)
                    break
                else:
                    break
        finally:
            self.publish()

    def ledger_update(self, ledger):
        if ledger is not None:
            ledger.set('pages', self.ledger_key, self.total)
            if self.native is not None:  # the chunk store's fixed index (core table, open files), counted once
                ledger.set('index', (self.ledger_key, 'chunk_store'), self.native.state()['index_bytes'],
                           basis='rust chunk store index bytes')


# Read-only state a thread router takes from the router it was made from (`NativeTileRouter.thread_router`).
_SHARED_FIELDS = ('bound_bytes', 'bound_memory_bytes', 'bounds_f32', 'bounds_traffic', 'bounds_skipped',
                  'landmarks_skipped',
                  'landmarks', 'landmark_bytes', 'n_groups', 'bounds_handle', 'components',
                  'owners', 'lookup', 'sizes', 'reverse', '_bounds_data')


def _counter(name, field):
    """A `QueryPages` counter: what the Python readers counted plus the native chunk store's share (`_ctx`)."""
    key = '_py_' + name

    def get(self):
        ctx = self.__dict__.get('_ctx')
        return self.__dict__.get(key, 0) + (getattr(ctx, field) if ctx is not None else 0)

    def put(self, value):
        ctx = self.__dict__.get('_ctx')
        self.__dict__[key] = value - (getattr(ctx, field) if ctx is not None else 0)
    return property(get, put)


class QueryPages:
    transit_reads = _counter('transit_reads', 'reads')
    transit_bytes_read = _counter('transit_bytes_read', 'bytes')
    transit_hits = _counter('transit_hits', 'hits')
    transit_evictions = _counter('transit_evictions', 'evictions')
    detail_reads = _counter('detail_reads', 'detail_reads')
    detail_hits = _counter('detail_hits', 'detail_hits')
    bytes_read = _counter('bytes_read', 'detail_bytes')  # page bytes (Python) + detail block bytes

    def __init__(self, store, directory, params, budget, library=None, profile=None, share=None,
                 share_cache=False):
        """`share`: a `QueryPages` of the same sidecar (another thread's router): its bound graph, landmarks and
        weak components are used as they are (immutable after load), not loaded again; streams, counters and the
        core table are this object's own. `share_cache`: also use `share`'s `PageCache` (one LRU and one
        budget for both; WP2.2) instead of a cache of its own."""
        if share_cache and share is None:
            raise ValueError('share_cache needs share')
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
            self.compact = index['format'] in (compact.FORMAT_V2, compact.FORMAT_V3)
            self.core_format = 3 if index['format'] == compact.FORMAT_V3 else 2 if self.compact else 1
            if self.compact and not (library is not None and hasattr(library, 'opennav_tiles_unpack_blocks_v1')
                                     and hasattr(library, 'opennav_tiles_reweight_v1')):
                raise TileMismatchError('a compact sidecar needs the native tile library with unpack blocks')
            # the native store implements the 'pages-first' and 'lru' orders; under 'segmented' (WP-E, opt-in) the
            # Python readers keep the transit pieces (v2 cores only)
            policy = share.cache.policy if share_cache else _eviction_policy()
            use_chunks = self.compact and native_chunks_enabled(library) and policy in NATIVE_POLICIES
            if self.core_format == 3 and not use_chunks:
                raise TileMismatchError('a v3 sidecar needs the native tile library with the chunk store, '
                                        f'OPENNAV_NATIVE_CHUNKS not 0 and an eviction order in {NATIVE_POLICIES}')
            # the index lists as arrays (`EntryTable`); a thread router takes its owner's (see `_SHARED_FIELDS`)
            shared = share is not None and share._index_digests == _digests(index)
            self.pages = share.pages if shared else EntryTable(index['pages'])
            self.snap_entries = index.get('snap_blocks_v1')  # v1 (Python reader); v2 below (native)
            snap2 = index.get(SNAP_INDEX_KEY)
            self.snap_entries_v2 = (share.snap_entries_v2 if shared else
                                    EntryTable(snap2) if snap2 is not None else None)
            transit = index.get(compact.TRANSIT_KEYS[self.core_format])
            self.transit_entries = (share.transit_entries if shared else
                                    TransitTable(transit) if transit is not None and self.compact else transit)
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
        # Counters are this object's (one thread's): reads it made, hits it had, evictions it caused. With the
        # native chunk store, its share of them is in `_ctx` (see the counter properties below).
        self._ctx = _ChunkCtx() if use_chunks else None
        self._io_flushed = (0, 0, 0, 0, 0)
        self.reads = self.bytes_read = 0
        self.hits = self.evictions = 0
        self.cache = share.cache if share_cache else PageCache(budget)
        self.cache.users.add(self)
        self.chunks = None
        if use_chunks:
            with self.cache.lock:
                if self.cache.native is None:
                    self.cache.attach_native(NativeChunks(library, self.directory, self.transit_entries,
                                                          self.core_format, store.n_tiles, self.cache.budget,
                                                          self.cache.policy))
                elif self.cache.native.directory.resolve() != self.directory.resolve():
                    raise TileMismatchError('a shared page cache must be of one sidecar')
                self.chunks = self.cache.native
            self.core_size = self.chunks.core_size
        # Pointer to each search core this object holds (null otherwise), so the kernel can sweep a run of
        # resident cores without a round trip per sweep. Only cached cores are entered; `_core_refs` holds them
        # alive while the table points at them, so another thread's eviction never frees a core under a native
        # call of this one (it is dropped from this table when this thread is outside native calls).
        self.core_table = ((ct.c_void_p * store.n_tiles)()
                           if self.transit_entries is not None and not use_chunks else None)
        self._core_refs = {}
        self._core_dropped = []
        self._in_native = False
        self.transit_reads = self.transit_bytes_read = 0
        self.transit_hits = self.transit_evictions = 0
        self.detail_reads = self.detail_hits = 0
        self._details_stream = None
        self._details_fin = None
        self._pages_stream = None
        self._pages_fin = None
        self._transit_stream = None
        self._transit_fin = None
        self.bound_bytes = 0          # bounds.bin size: what the page budget is charged (>= the one copy kept)
        self.bound_memory_bytes = 0   # bytes the loaded bound graph holds (one copy: Rust, or Python if no library)
        self.bounds_f32 = False
        self.bounds_traffic = False  # the native bound graph has traffic deltas (`bounds_prep`)
        self.bounds_skipped = self.landmarks_skipped = None
        self.landmarks = self.landmark_bytes = 0
        self.n_groups = 0
        self.bounds_handle = None
        self._bounds_fin = None
        self._share = share  # keeps the owner (and so the Rust bound graph) alive while this object lives
        if share is not None:
            if (share.directory.resolve() != self.directory.resolve() or share._index_digests != _digests(index)
                    or share.tiles is not store.tiles):
                raise TileMismatchError('a shared QueryPages must be of the same package and sidecar')
            for name in _SHARED_FIELDS:
                if hasattr(share, name):
                    setattr(self, name, getattr(share, name))
            self._index_digests = share._index_digests
            return
        self._index_digests = _digests(index)
        if 'bounds' in index:
            size, digest = index['bounds']
            if size > budget:
                self.bounds_skipped = (f'bounds.bin ({size} bytes) is larger than the page budget ({budget} bytes)')
            else:
                self._load_bounds(store, index, library, size, digest, budget)
        for reason in (self.bounds_skipped, self.landmarks_skipped):
            if reason is None:
                continue
            # Never silent (WP1.1): routes are the same without bounds or landmarks, but long trips cost several
            # times more CPU. OPENNAV_REQUIRE_BOUNDS=1 makes it an error (measurement runs: --require-bounds).
            message = f'{reason}; routes are unchanged but long trips get much slower. Raise the cache budget.'
            if os.environ.get('OPENNAV_REQUIRE_BOUNDS', '') not in ('', '0'):
                raise TileError(message)
            warnings.warn(message, RuntimeWarning, stacklevel=3)
        # Weak components (optional, a few bytes per island edge): unreachable trips fail before they search.
        self.components = None
        if 'components' in index:
            size, digest = index['components']
            try:
                with BoundedReader(self.directory / COMPONENTS_FILE) as stream:
                    data = stream.read(size + 1)
            except OSError as error:
                raise TileIntegrityError(f'the index lists {COMPONENTS_FILE}, which cannot be read') from error
            if len(data) != size or sha256_bytes(data) != digest:
                raise TileIntegrityError('invalid weak component digest')
            self.components = _Components(data, store.n_tiles)
            del data

    def _load_bounds(self, store, index, library, size, digest, budget):
        """Read and check `bounds.bin`, and keep one copy of the bound graph: the Rust `BoundsGraph` when the
        library has the v2 kernel (the decoded file is dropped), else the Python arrays of the legacy solver."""
        with BoundedReader(self.directory / 'bounds.bin') as stream:
            data = stream.read(size + 1)
        if len(data) != size or sha256_bytes(data) != digest:
            raise TileIntegrityError('invalid native bounds digest')
        header, columns = decode_tile(data)
        sizes, lookup = columns['sizes'], columns['lookup']
        expected = [(tile['edges'], tile['ghosts']) for tile in store.tiles]
        if (sizes.dtype != np.uint32 or not sizes.flags.aligned or not sizes.flags.c_contiguous
                or not np.array_equal(sizes, expected) or lookup.shape != (sum(row[1] for row in expected),)):
            raise TileIntegrityError('invalid native bound dimensions')
        self.n_groups = len(columns['owners'])
        self.bound_bytes = size
        native = (library is not None and hasattr(library, 'opennav_tiles_bounds_graph_new_v1')
                  and hasattr(library, 'opennav_tiles_v2_begin_v1'))
        if not native:  # legacy solver (`bounds`): Python keeps the graph
            self.owners, self.lookup, self.sizes = columns['owners'], lookup, sizes
            self.reverse = (columns['data'], columns['indices'], columns['indptr'])  # CSR parts; v1 `bounds` only
            self._bounds_data = data
            self.bound_memory_bytes = size
            return
        weights = os.environ.get('OPENNAV_BOUND_WEIGHTS', 'f32')
        if weights not in ('f32', 'f64'):
            raise ValueError(f"OPENNAV_BOUND_WEIGHTS must be 'f32' or 'f64', not {weights!r}")
        handle, self.bounds_f32 = _bounds_graph(library, columns, len(expected), compact=weights == 'f32')
        self.bounds_handle = handle
        self._bounds_fin = weakref.finalize(self, library.opennav_tiles_bounds_graph_free_v1, handle)
        from .bounds_prep import attach_traffic
        self.bounds_traffic = attach_traffic(library, handle, header, columns, self.n_groups)
        del columns, sizes, lookup, data  # the Rust graph is the only copy
        if 'landmarks' in index and hasattr(library, 'opennav_tiles_bounds_graph_set_landmarks_v1'):
            if size + index['landmarks'][0] <= budget:
                self._load_landmarks(library, index, digest, self.n_groups)
            else:
                self.landmarks_skipped = (f"landmarks.bin ({index['landmarks'][0]} bytes) and bounds.bin do not fit "
                                          f'the page budget ({budget} bytes)')
        bytes_fn = getattr(library, 'opennav_tiles_bounds_graph_bytes_v1', None)
        self.bound_memory_bytes = int(bytes_fn(handle)) if bytes_fn is not None else size + self.landmark_bytes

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
        cache = self.cache
        with cache.lock:
            available, pinned = admit(total)
            if total <= available:
                cache.trim(available - total, self, pinned=pinned)
            for key, size, value in items:
                if key in cache.transit_cache:  # another thread admitted it meanwhile
                    cache.duplicate_reads += 1
                elif cache.total + size <= available:
                    cache.put_transit(key, size, value, self)

    def flush_io(self):
        """Add the native store's reads since the last flush to `fileio`'s process counters (logical reads, by
        file), so the measurement sees them like `BoundedReader` reads."""
        ctx = self._ctx
        if ctx is None:
            return
        now = (ctx.reads, ctx.bytes, ctx.detail_reads, ctx.detail_bytes, ctx.drops)
        before, self._io_flushed = self._io_flushed, now
        delta = [a - b for a, b in zip(now, before)]
        if any(delta):
            fileio.count_reads('transit.bin', delta[0], delta[1])
            fileio.count_reads('details.bin', delta[2], delta[3], drops=delta[4])

    def call_chunks(self, call, admit):
        """Run a chunk store call (`call()` returns its status); when the store asks Python to make room, make it
        (`admit(bytes)`, under the cache lock) and repeat the call once with `force`. Returns the status."""
        ctx = self._ctx
        ctx.force = 0
        while True:
            status = call()
            if status != NEED_ROOM:
                ctx.force = 0
                if status == CHUNK_ERROR:
                    raise chunk_error(ctx)
                return status
            with self.cache.lock:
                admit(int(ctx.need_bytes))
            ctx.force = 1

    def _details_native(self, owner, columns, blocks, admit):
        edges = int(self.tiles[owner]['edges'])
        offsets, shas = columns['detail_off'], columns['detail_sha']
        de = compact.DETAIL_EDGES
        n_blocks = -(-edges // de)
        req = np.unique(np.asarray(blocks, dtype=np.int64))
        if (offsets.dtype != np.uint64 or offsets.shape != (n_blocks + 1,) or shas.dtype != np.uint8
                or shas.shape != (n_blocks, 32) or (len(req) and (req[0] < 0 or req[-1] >= n_blocks))):
            raise TileIntegrityError(f'native page {owner}: invalid detail directory')
        req = req.astype(np.uint32)
        keys = np.empty(len(req) * de, dtype='<u8')
        lengths = np.empty(len(req) * de, dtype='<f8')
        at = np.empty(len(req), dtype=np.uint32)
        offsets, shas = np.ascontiguousarray(offsets), np.ascontiguousarray(shas)
        native, ctx = self.chunks, self._ctx
        lib = native.lib
        self.call_chunks(lambda: lib.opennav_chunks_details_v1(
            native.handle, ct.addressof(ctx), owner, edges, de, offsets.ctypes.data, shas.ctypes.data, n_blocks,
            req.ctypes.data, len(req), keys.ctypes.data, lengths.ctypes.data, len(keys), at.ctypes.data), admit)
        out = {}
        for b, start in zip(req.tolist(), at.tolist()):
            n = min(edges, (b + 1) * de) - b * de
            out[b] = keys[start:start + n], lengths[start:start + n]
        return out

    def details(self, owner, columns, blocks, admit):
        """{block: (edge keys, lengths)} for detail blocks `blocks` of compact page `owner` (`columns`, already
        checked). `admit(size)` makes room and returns (available bytes, pinned pages)."""
        if self.chunks is not None:
            return self._details_native(owner, columns, blocks, admit)
        out, missing = {}, []
        lru = self.cache
        with lru.lock:
            for block in blocks:
                hit = lru.transit_cache.get(('detail', (owner, block)))
                if hit is None:
                    missing.append(block)
                else:
                    lru.touch_transit(('detail', (owner, block)))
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
        lru = self.cache
        items = []
        stream = None
        for owner, core, blocks in requests:
            missing = []
            with lru.lock:
                for block in blocks:
                    key = ('ublock', (owner, block))
                    hit = lru.transit_cache.get(key)
                    if hit is None:
                        missing.append(block)
                    else:
                        lru.touch_transit(key)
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

    # The cache's state, under the names it had when each `QueryPages` kept its own.
    @property
    def decoded(self):
        return self.cache.decoded

    @property
    def transit_cache(self):
        return self.cache.transit_cache

    @property
    def resident(self):
        return self.cache.resident

    @property
    def transit_resident(self):
        return self.cache.transit_resident

    @property
    def total_resident(self):
        return self.cache.total

    # ---- this object's core table (read by `opennav_tiles_v2_run_cores_v1` in this object's thread only)
    def adopt_core(self, owner, core):
        """Enter cached core `core` in this object's table (caller holds the cache lock)."""
        if self._core_refs.get(owner) is not core:
            self._core_refs[owner] = core
            self.core_table[owner] = ct.addressof(core.page)

    def drop_core(self, owner, core, now):
        """`core` left the cache (caller holds the cache lock). Leave the table now if this object's thread is
        not inside a native call (`now`, or `_in_native` false: under the lock and the GIL it cannot enter one
        meanwhile), else when that call returns (`native_cores`)."""
        if self._core_refs.get(owner) is not core:
            return
        if now or not self._in_native:
            self.core_table[owner] = None
            del self._core_refs[owner]
        else:
            self._core_dropped.append((owner, core))

    @contextmanager
    def native_cores(self):
        """Around a native call that reads `core_table`: no other thread changes the table meanwhile; cores they
        evict leave it when the call returns."""
        lock = self.cache.lock
        with lock:
            self._in_native = True
        try:
            yield self.core_table
        finally:
            with lock:
                self._in_native = False
                dropped, self._core_dropped = self._core_dropped, []
                for owner, core in dropped:
                    self.drop_core(owner, core, True)

    def touch_cores(self, owners):
        """Recency of cores the kernel just swept from the table: the same as one `load_core` hit each."""
        cache = self.cache
        with cache.lock:
            if cache.policy == 'segmented':
                for owner in owners:  # (another thread may have evicted one: this table still held it)
                    cache.touch_transit(('core', owner))
            else:
                lru, used = cache.transit_cache, (cache._used if cache.policy == 'lru' else None)
                clock = cache._clock
                for owner in owners:
                    key = ('core', owner)
                    if key in lru:  # another thread may have evicted it (this table still held it)
                        lru.move_to_end(key)
                        if used is not None:
                            clock += 1
                            used[key] = clock
                cache._clock = clock
        self.transit_hits += len(owners)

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
        """Evict cached entries until the cache holds at most `available` bytes; never a page of a live query,
        nor one in `pinned`."""
        with self.cache.lock:
            self.cache.trim(available, self, pinned=pinned)

    @staticmethod
    def _available(available):
        """`available` is a byte count or a function returning one now (it is read under the cache lock, after
        the file read, when other threads may have changed what the budget has room for)."""
        return available() if callable(available) else available

    def load(self, stream, owner, available, pinned=()):
        cache = self.cache
        with cache.lock:
            columns = cache.decoded.get(owner)
            if columns is not None:
                cache.touch_page(owner)
                self.hits += 1
                return columns
        if stream is None:
            stream = self._get_pages_stream()
        size = self.pages[owner][1]
        columns = _columns(stream, owner, self.pages)
        self.reads += 1
        self.bytes_read += size
        with cache.lock:
            if owner in cache.decoded:  # another thread loaded it meanwhile: keep one copy
                cache.duplicate_reads += 1
                cache.touch_page(owner)
                return cache.decoded[owner]
            available = self._available(available)
            if size <= available:
                cache.trim(available - size, self, pinned=pinned)
                if cache.total + size <= available:
                    cache.put_page(owner, columns, size)
        return columns

    def _load_transit_chunk(self, owner, slot_idx, kind, available, pinned=()):
        key = (kind, owner)
        cache = self.cache
        with cache.lock:
            hit = cache.transit_cache.get(key)
            if hit is not None:
                cache.touch_transit(key)
                self.transit_hits += 1
                if kind == 'core':
                    self.adopt_core(owner, hit[1])
                return hit[1]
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
        with cache.lock:
            hit = cache.transit_cache.get(key)
            if hit is not None:  # another thread loaded it meanwhile: keep one copy
                cache.duplicate_reads += 1
                cache.touch_transit(key)
                if kind == 'core':
                    self.adopt_core(owner, hit[1])
                return hit[1]
            available = self._available(available)
            if size <= available:
                cache.trim(available - size, self, pinned=pinned)
                if cache.total + size <= available:
                    cache.put_transit(key, size, obj, self)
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
