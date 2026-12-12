"""Offline, profile-bound search pages. One checked tile at a time, no graph load."""
from __future__ import annotations

from collections import OrderedDict
from contextlib import nullcontext
from dataclasses import asdict
import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import dijkstra

from ..engine.profile import CostModel, Params
from .build import manifest_hash
from .format import decode_tile, encode_tile
from .keys import NONE32, TileIntegrityError, TileMismatchError, sha256_bytes
from .snap_pages import write_snap_pages


def _groups(tile, fine):
    nodes = tile.c['ghost_dst_node']
    coords = np.column_stack((tile.c['node_lat'][nodes], tile.c['node_lon'][nodes]))
    cells = np.floor(coords * (200 if fine else 100))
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


def _overlay(store, groups, directory, params, pages, stats):
    """Collapse nearby entrances within a tile for a relaxed, directed lower bound only."""
    sizes = np.array([(tile['edges'], tile['ghosts']) for tile in store.tiles], dtype=np.uint32)
    bases = np.cumsum(sizes[:, 1], dtype=np.int64) - sizes[:, 1]
    owners = []
    for owner, ids in enumerate(groups):
        count = int(ids.max(initial=-1)) + 1
        ids += len(owners)
        owners.extend([owner] * count)
    if not owners or len(owners) > 8192:
        return None
    lookup = np.concatenate(groups)
    rows, cols, values = [], [], []
    with (directory / 'pages.bin').open('rb') as stream:
        for owner, ids in enumerate(groups):
            if not len(ids):
                continue
            columns = _columns(stream, owner, pages)
            stats['page_reads'] += 1
            stats['page_bytes_read'] += pages[owner][1]
            heads, slots = columns['dst_tile'], columns['dst_slot']
            exits = np.flatnonzero((heads != owner) & (slots != NONE32))
            if not len(exits):
                continue
            targets = heads[exits]
            indices = bases[targets] + slots[exits] - sizes[targets, 0]
            destinations, inverse = np.unique(lookup[indices], return_inverse=True)
            length = int(sizes[owner].sum())
            graph = csr_matrix((_floor(columns, params), columns['arc_out'], columns['arc_off']),
                               shape=(length, length))
            for group in np.unique(ids):
                sources = np.flatnonzero(ids == group) + sizes[owner, 0]
                distances = dijkstra(graph, indices=sources, min_only=True)[exits]
                best = np.full(len(destinations), np.inf)
                np.minimum.at(best, inverse, distances)
                reachable = np.isfinite(best)
                values.extend(best[reachable])
                rows.extend(destinations[reachable])
                cols.extend([group] * int(reachable.sum()))
                if len(values) > 500_000:
                    return None
    reverse = csr_matrix((values, (rows, cols)), shape=(len(owners), len(owners)))
    return encode_tile({}, dict(owners=np.array(owners, dtype=np.int32), lookup=lookup, sizes=sizes,
                                data=reverse.data, indices=reverse.indices, indptr=reverse.indptr))


def _identity(store, params):
    return dict(format='native-car-pages-v1', package=store.manifest['manifest_hash'], params=asdict(params))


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


def prepare_pages(store, directory, params=None, *, fine_bounds=False, snap_index=False):
    """Write a new immutable sidecar directory, publishing its index last."""
    params = params or Params.load()
    store.check_params(params)
    if not store.check_tiles:
        raise ValueError('page preparation requires checked source tiles')
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=False)
    index = _identity(store, params)
    index['pages'] = []
    groups = [] if store.n_tiles <= 8192 and sum(tile['ghosts'] for tile in store.tiles) <= 250_000 else None
    if snap_index:
        index['snap_blocks_v1'] = []
    snap_file = (directory / 'snap.bin').open('xb') if snap_index else nullcontext()
    with snap_file as blocks, (directory / 'pages.bin').open('xb') as stream:
        for owner in range(store.n_tiles):
            tile = store.load(owner)
            if blocks is not None:
                index['snap_blocks_v1'].append(write_snap_pages(tile, blocks))
            if groups is not None:
                groups.append(_groups(tile, fine_bounds))
            data = _encode(tile, params)
            index['pages'].append([stream.tell(), len(data), sha256_bytes(data)])
            stream.write(data)
            del tile, data
    stats = dict(page_reads=0, page_bytes_read=0)
    if groups is not None:
        overlay = _overlay(store, groups, directory, params, index['pages'], stats)
        if overlay:
            (directory / 'bounds.bin').write_bytes(overlay)
            index['bounds'] = [len(overlay), sha256_bytes(overlay)]
    index['manifest_hash'] = manifest_hash(index)
    (directory / 'index.json').write_text(json.dumps(index, sort_keys=True))
    return stats


class QueryPages:
    def __init__(self, store, directory, params, budget):
        self.directory = Path(directory)
        try:
            index = json.loads((self.directory / 'index.json').read_text())
            if index['manifest_hash'] != manifest_hash(index) or len(index['pages']) != store.n_tiles:
                raise TileIntegrityError('invalid native page index')
            if any(index[key] != value for key, value in _identity(store, params).items()):
                raise TileMismatchError('rebuild native pages for this package and profile')
            self.pages = index['pages']
            self.snap_entries = index.get('snap_blocks_v1')
            self.path = self.directory / 'pages.bin'
            if self.path.stat().st_size != sum(size for _, size, _ in self.pages):
                raise TileIntegrityError('incorrect native page file size')
        except (KeyError, ValueError, TypeError, OSError) as error:
            raise TileIntegrityError('cannot open native page index') from error
        self.params = params
        self.tiles = store.tiles
        self.reads = self.bytes_read = 0
        self.decoded = OrderedDict()
        self.resident = self.hits = self.evictions = 0
        self.bound_bytes = 0
        if 'bounds' in index and index['bounds'][0] <= budget:
            size, digest = index['bounds']
            with (self.directory / 'bounds.bin').open('rb') as stream:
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
            self.reverse = csr_matrix((columns['data'], columns['indices'], columns['indptr']),
                                      shape=(len(self.owners), len(self.owners)))
            self.bound_bytes = size

    def bounds(self, targets, cache):
        '''Price the last entry into a goal tile; earlier visits may exit again.'''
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
        reverse = self.reverse
        augmented = csr_matrix((np.concatenate((reverse.data, final[groups])),
                                np.concatenate((reverse.indices, groups.astype(np.int32))),
                                np.append(reverse.indptr, np.int32(reverse.nnz + len(groups)))),
                               shape=(count + 1, count + 1))
        return dijkstra(augmented, indices=count)[self.lookup]

    def trim(self, available):
        while self.resident > available:
            owner, _ = self.decoded.popitem(last=False)
            self.resident -= self.pages[owner][1]
            self.evictions += 1

    def load(self, stream, owner, available):
        if owner in self.decoded:
            self.decoded.move_to_end(owner)
            self.hits += 1
            return self.decoded[owner]
        size = self.pages[owner][1]
        columns = _columns(stream, owner, self.pages)
        self.reads += 1
        self.bytes_read += size
        if size <= available:
            self.trim(available - size)
            self.decoded[owner] = columns
            self.resident += size
        return columns

    def reweight(self, owner, columns, departure, traffic):
        shell = CostModel.__new__(CostModel)
        shell.g = SimpleNamespace(cls=columns['cls'])
        shell.p = self.params
        shell._urban = columns['urban']
        shell._geo_cache = columns['inbound'], columns['dist_core_km']
        shell.free_time = columns['free']
        times = shell.edge_times(departure, traffic)
        weights = columns['route'][columns['route_id']] + times[columns['arc_out']]
        np.maximum(weights, 1e-6, out=weights)
        counts = self.tiles[owner]
        tile = SimpleNamespace(id=owner, n_edges=counts['edges'], n_ghosts=counts['ghosts'],
                               n_arcs=counts['arcs'], c=columns)
        return tile, times, weights
