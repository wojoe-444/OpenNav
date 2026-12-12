"""Opt-in Rust tile sweeps over the ordinary checked TileStore. See native/tiles.md."""
from __future__ import annotations

import ctypes as ct
from collections import OrderedDict
from contextlib import contextmanager, nullcontext
from datetime import datetime
import math
import os
from pathlib import Path
import sys

import numpy as np

from ..engine.native import library_path
from ..engine.search import traversed_fractions
from .keys import NONE32, SearchLimitError, SnapError, TileIntegrityError
from .native_pages import QueryPages
from .router import EdgeRef, TileRoute, TileRouter, TileSnap


class _Endpoint(ct.Structure):
    _fields_ = [('tile', ct.c_uint32), ('local', ct.c_uint32), ('head', ct.c_uint32),
                ('slot', ct.c_uint32), ('fraction', ct.c_double), ('seconds', ct.c_double)]


class _Page(ct.Structure):
    _fields_ = [('tile', ct.c_uint32), ('edges', ct.c_uint32), ('slots', ct.c_uint32),
                ('arcs', ct.c_uint32), ('offsets', ct.c_void_p), ('outgoing', ct.c_void_p),
                ('weights', ct.c_void_p), ('heads', ct.c_void_p), ('slots_at_head', ct.c_void_p)]


class _Step(ct.Structure):
    _fields_ = [('tile', ct.c_uint32), ('local', ct.c_uint32), ('slot', ct.c_uint32)]


class _Report(ct.Structure):
    _fields_ = [('next', ct.c_uint32), ('states', ct.c_uint32), ('expansions', ct.c_uint64),
                ('cost', ct.c_double), ('path', ct.POINTER(_Step)), ('length', ct.c_size_t)]


def tile_library_path():
    return Path(os.environ.get('OPENNAV_TILE_LIBRARY') or library_path()).resolve()


def _library(path):
    library = ct.PyDLL(str(path))
    library.opennav_tiles_begin_v1.argtypes = [
        ct.c_uint32, ct.c_uint32, ct.POINTER(_Endpoint), ct.c_size_t, ct.POINTER(_Endpoint), ct.c_size_t,
        ct.POINTER(ct.c_void_p), ct.POINTER(_Report)]
    library.opennav_tiles_begin_v1.restype = ct.c_int32
    library.opennav_tiles_step_v1.argtypes = [ct.c_void_p, ct.POINTER(_Page), ct.POINTER(_Report)]
    library.opennav_tiles_step_v1.restype = ct.c_int32
    library.opennav_tiles_free_v1.argtypes = [ct.c_void_p]
    library.opennav_tiles_free_v1.restype = None
    return library


def _address(array, dtype, size):
    if (array.dtype != dtype or array.shape != (size,) or not array.flags.c_contiguous
            or not array.flags.aligned or not array.ctypes.data or not 0 <= size <= NONE32):
        raise TileIntegrityError('invalid tile column for native search')
    return array.ctypes.data


class _TurnPage:
    """Own copies, never views that would pin the geometry or other file bytes."""

    def __init__(self, tile, weights, times=None):
        columns = tile.c
        edges, arcs = tile.n_edges, tile.n_arcs
        slots = edges + tile.n_ghosts
        self.c = {key: columns[key].copy() for key in ('arc_off', 'arc_out', 'dst_tile', 'dst_slot')}
        if times is not None:
            self.c.update({key: columns[key].copy() for key in ('edge_key', 'length_m', 'eta', 'eta_id')})
            self.c['edge_time'] = times
        self.c['weights'] = weights
        self.nbytes = sum(column.nbytes for column in self.c.values())
        offsets, outgoing = self.c['arc_off'], self.c['arc_out']
        heads, head_slots = self.c['dst_tile'], self.c['dst_slot']
        self.page = _Page(tile.id, edges, slots, arcs, _address(offsets, np.int64, slots + 1),
                          _address(outgoing, np.uint32, arcs), _address(weights, np.float64, arcs),
                          _address(heads, np.uint32, edges), _address(head_slots, np.uint32, edges))
        if not np.isfinite(weights).all() or (weights <= 0).any():
            raise TileIntegrityError('invalid turn weights for native search')

    def real_turns(self, incoming, outgoing):
        offsets, arcs = self.c['arc_off'], self.c['arc_out']
        result = np.empty(len(incoming))
        for index, (slot, edge) in enumerate(zip(incoming, outgoing)):
            for arc in range(offsets[slot], offsets[slot + 1]):
                if arcs[arc] == edge:
                    result[index] = self.c['eta'][self.c['eta_id'][arc]]
                    break
            else:
                raise TileIntegrityError('missing turn in native path')
        return result


class _QueryCache:
    """The page lifetime and departure are both scoped to a single search."""

    def __init__(self, router, stream, departure, traffic):
        self.router = router
        self.stream = stream
        self.departure = departure
        self.traffic = traffic
        self.pages = OrderedDict()
        self.resident = 0

    def page(self, owner):
        router = self.router
        if owner in self.pages:
            self.pages.move_to_end(owner)
            return self.pages[owner]
        router.page_misses += 1
        if self.stream is not None:
            columns = router.prepared.load(self.stream, owner, router.page_budget - self.resident)
            router.peak_page_bytes = max(router.peak_page_bytes, self.resident + router.prepared.resident)
            tile, times, weights = router.prepared.reweight(owner, columns, self.departure, self.traffic)
            entry = _TurnPage(tile, weights, times)
        else:
            with router.cache.acquire(owner) as tile:
                entry = _TurnPage(tile, tile.derive(router.params, self.departure, self.traffic)['arc_w'])
        while self.pages and self.resident + entry.nbytes > router.page_budget:
            self.resident -= self.pages.popitem(last=False)[1].nbytes
        if entry.nbytes <= router.page_budget:
            self.pages[owner] = entry
            self.resident += entry.nbytes
            if router.prepared:
                router.prepared.trim(router.page_budget - self.resident)
            retained = self.resident + (router.prepared.resident if router.prepared else 0)
            router.peak_page_bytes = max(router.peak_page_bytes, retained)
        return entry

    @contextmanager
    def details(self, owner):
        if self.stream is not None:
            entry = self.page(owner)
            yield entry.c, entry.c['edge_time'], entry.real_turns
        else:
            params = self.router.params
            with self.router.cache.acquire(owner) as tile:
                times = tile.derive(params, self.departure, self.traffic)['edge_time']
                yield tile.c, times, lambda incoming, outgoing: tile.shell(params).turn_costs(
                    incoming, outgoing, routing=False)


def _check(status, limit):
    if status == -2:
        raise SearchLimitError(f'query exceeded {limit} states')
    if status == -3:
        raise SnapError('no route found between origin and destination')
    if status:
        raise TileIntegrityError(f'invalid native tile search data (status {status})')


class NativeTileRouter(TileRouter):
    """Same route/search interface as TileRouter. One worker per instance; fixed Params."""

    def __init__(self, store, params=None, *, library=None, cache_bytes=150_000_000, pages=None, **kwargs):
        raw_bytes = min(int(cache_bytes) // 4, max(tile['bytes'] for tile in store.tiles) * 3)
        super().__init__(store, params, cache_bytes=raw_bytes, **kwargs)
        self.page_budget = int(cache_bytes) - raw_bytes
        if not (0 <= self.max_states <= NONE32 and store.n_tiles < NONE32 and self.cache.max_bytes >= 0):
            raise ValueError('invalid state limit, tile count or cache size')
        self.library = _library(library or tile_library_path())
        self.prepared = QueryPages(store, pages, self.params, self.page_budget) if pages is not None else None
        if self.prepared and self.prepared.snap_entries is not None and self.snap_mode == 'oracle':
            from .snap_pages import SnapPages
            self.snap_pages = SnapPages(pages, self.prepared.snap_entries, store.n_tiles, raw_bytes)
            self.cache.max_bytes = 0
        if self.prepared and self.prepared.bound_bytes:
            self.page_budget -= self.prepared.bound_bytes
            self.library.opennav_tiles_bounds_v1.argtypes = [ct.c_void_p, ct.c_void_p, ct.c_size_t,
                                                            ct.c_void_p, ct.c_size_t]
            self.library.opennav_tiles_bounds_v1.restype = ct.c_int32
        self.last_sweeps = self.last_expansions = 0
        self.peak_page_bytes = self.page_misses = 0

    def _run(self, handle, report, cache):
        touched = set()
        while report.next != NONE32:
            owner = report.next
            touched.add(owner)
            entry = cache.page(owner)
            _check(self.library.opennav_tiles_step_v1(handle, ct.byref(entry.page), ct.byref(report)), self.max_states)
            self.last_sweeps += 1
            del entry
        return len(touched)

    def _endpoints(self, snap, cache):
        if not snap.edges:
            raise SnapError('empty snap')
        endpoints = (_Endpoint * len(snap.edges))()
        for index, (ref, fraction) in enumerate(snap.edges):
            if not (0 <= ref.tile < self.store.n_tiles and 0 <= ref.local < self.store.tiles[ref.tile]['edges']
                    and 0 <= fraction <= 1.0 + 8 * sys.float_info.epsilon):
                raise ValueError('invalid tile snap')
            with cache.details(ref.tile) as (columns, times, real_turns):
                if int(columns['edge_key'][ref.local]) != ref.key:
                    raise TileIntegrityError('snap edge does not match package')
                seconds = float(times[ref.local])
                if not math.isfinite(seconds) or seconds < 0:
                    raise TileIntegrityError('invalid snap edge time')
                endpoints[index] = _Endpoint(ref.tile, ref.local, int(columns['dst_tile'][ref.local]),
                                             int(columns['dst_slot'][ref.local]), fraction, seconds)
            del columns, times, real_turns
        return endpoints

    def search(self, src: TileSnap, dst: TileSnap, departure: datetime | None, traffic: bool = True) -> TileRoute:
        self.last_sweeps = self.last_expansions = 0
        if traffic and departure is None:
            departure = datetime.now()
        with (self.prepared.path.open('rb') if self.prepared else nullcontext()) as stream:
            return self._search(src, dst, _QueryCache(self, stream, departure, traffic))

    def _search(self, src, dst, cache):
        starts = self._endpoints(src, cache)
        targets = self._endpoints(dst, cache)
        handle, report = ct.c_void_p(), _Report()
        try:
            _check(self.library.opennav_tiles_begin_v1(
                self.store.n_tiles, self.max_states, starts, len(starts), targets, len(targets),
                ct.byref(handle), ct.byref(report)), self.max_states)
            if report.next != NONE32 and self.prepared and self.prepared.bound_bytes:
                bounds = self.prepared.bounds(targets, cache)
                _check(self.library.opennav_tiles_bounds_v1(
                    handle, self.prepared.sizes.ctypes.data, self.store.n_tiles,
                    _address(bounds, np.float64, len(bounds)), len(bounds)), self.max_states)
                del bounds
            touched = self._run(handle, report, cache)
            self.last_expansions = report.expansions
            steps = [(step.tile, step.local, step.slot) for step in report.path[:report.length]]
        finally:
            if handle.value:
                self.library.opennav_tiles_free_v1(handle)
        start = next(point.fraction for point in starts if steps[0][:2] == (point.tile, point.local))
        end = next(point.fraction for point in targets if steps[-1][:2] == (point.tile, point.local))
        refs, distance, duration = self._unpack(steps, start, end, cache)
        return TileRoute(distance, duration, report.cost, refs, start, end, touched, report.states)

    def _unpack(self, steps, start, end, cache):
        """Group by turn owner for a single pass per path tile, then sum in path order."""
        count = len(steps)
        fractions = traversed_fractions(count, start, end)
        times, lengths, turns = np.zeros(count), np.zeros(count), np.zeros(count)
        refs = [None] * count
        groups = {}
        for index, (owner, local, slot) in enumerate(steps):
            groups.setdefault(owner, []).append(index)
        for owner, positions in groups.items():
            with cache.details(owner) as (columns, edge_time, real_turns):
                local = np.array([steps[index][1] for index in positions])
                for index, edge in zip(positions, local):
                    refs[index] = EdgeRef(owner, int(edge), int(columns['edge_key'][edge]))
                times[positions] = edge_time[local] * fractions[positions]
                lengths[positions] = columns['length_m'][local] * fractions[positions]
                skip = int(positions[0] == 0)
                entering = positions[skip:]
                if entering:
                    incoming = np.array([steps[index-1][2] for index in entering])
                    turns[entering] = real_turns(incoming, local[skip:])
            del columns, edge_time, real_turns
        return refs, float(lengths.sum()), float((times + turns).sum())
