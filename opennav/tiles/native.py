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
import threading
import weakref

import numpy as np

from ..engine.native import library_path
from ..engine.search import traversed_fractions
from .keys import NONE32, NoRouteError, SearchLimitError, SnapError, TileIntegrityError
from .native_pages import _CHUNK_API, QueryPages, _CorePage, _declare_chunks
from .router import EdgeList, EdgeRef, TileRoute, TileRouter, TileSnap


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


class _StepV2(ct.Structure):
    _fields_ = [('tile', ct.c_uint32), ('local', ct.c_uint32), ('slot', ct.c_uint32), ('kind', ct.c_uint32)]


class _ReportV2(ct.Structure):
    _fields_ = [('next', ct.c_uint32), ('states', ct.c_uint32), ('expansions', ct.c_uint64),
                ('cost', ct.c_double), ('path', ct.POINTER(_StepV2)), ('length', ct.c_size_t)]


def tile_library_path():
    return Path(os.environ.get('OPENNAV_TILE_LIBRARY') or library_path()).resolve()


def _library(path):
    # CDLL: every call releases the GIL (WP1.4 / WP2.2), so routers in other threads run Python meanwhile. Safe
    # because the library never calls back into Python, and every buffer a call reads is owned by the calling
    # router (its caches, its workspace), which one thread uses at a time (`NativeTileRouter._lock`), or is
    # immutable after load (the bound graph and its landmarks, shared by `thread_router`).
    library = ct.CDLL(str(path))
    library.opennav_tiles_begin_v1.argtypes = [
        ct.c_uint32, ct.c_uint32, ct.POINTER(_Endpoint), ct.c_size_t, ct.POINTER(_Endpoint), ct.c_size_t,
        ct.POINTER(ct.c_void_p), ct.POINTER(_Report)]
    library.opennav_tiles_begin_v1.restype = ct.c_int32
    library.opennav_tiles_step_v1.argtypes = [ct.c_void_p, ct.POINTER(_Page), ct.POINTER(_Report)]
    library.opennav_tiles_step_v1.restype = ct.c_int32
    library.opennav_tiles_free_v1.argtypes = [ct.c_void_p]
    library.opennav_tiles_free_v1.restype = None
    if hasattr(library, 'opennav_tiles_reweight_v1'):
        library.opennav_tiles_reweight_v1.argtypes = [
            ct.c_size_t, ct.c_size_t,
            ct.c_void_p, ct.c_void_p, ct.c_void_p, ct.c_void_p, ct.c_void_p,
            ct.c_void_p, ct.c_size_t,
            ct.c_double, ct.c_double, ct.c_double, ct.c_double, ct.c_int32,
            ct.c_void_p, ct.c_size_t, ct.c_void_p, ct.c_uint32, ct.c_void_p,
            ct.c_void_p, ct.c_void_p,
        ]
        library.opennav_tiles_reweight_v1.restype = ct.c_int32
    if hasattr(library, 'opennav_tiles_bounds_graph_new_v1'):
        library.opennav_tiles_bounds_graph_new_v1.argtypes = [
            ct.c_size_t, ct.c_void_p, ct.c_size_t, ct.c_void_p, ct.c_size_t,
            ct.c_void_p, ct.c_void_p, ct.c_void_p, ct.c_size_t, ct.POINTER(ct.c_void_p),
        ]
        library.opennav_tiles_bounds_graph_new_v1.restype = ct.c_int32
        library.opennav_tiles_bounds_graph_free_v1.argtypes = [ct.c_void_p]
        library.opennav_tiles_bounds_graph_free_v1.restype = None
    if hasattr(library, 'opennav_tiles_bounds_graph_new_v2'):
        library.opennav_tiles_bounds_graph_new_v2.argtypes = [
            ct.c_size_t, ct.c_void_p, ct.c_size_t, ct.c_void_p, ct.c_size_t,
            ct.c_void_p, ct.c_void_p, ct.c_void_p, ct.c_size_t, ct.c_uint32, ct.POINTER(ct.c_uint32),
            ct.POINTER(ct.c_void_p),
        ]
        library.opennav_tiles_bounds_graph_new_v2.restype = ct.c_int32
        library.opennav_tiles_bounds_graph_bytes_v1.argtypes = [ct.c_void_p]
        library.opennav_tiles_bounds_graph_bytes_v1.restype = ct.c_uint64
    if hasattr(library, 'opennav_tiles_bounds_landmarks_build_v1'):
        library.opennav_tiles_bounds_landmarks_build_v1.argtypes = [
            ct.c_void_p, ct.c_size_t, ct.c_void_p, ct.c_void_p, ct.POINTER(ct.c_size_t)]
        library.opennav_tiles_bounds_landmarks_build_v1.restype = ct.c_int32
        library.opennav_tiles_bounds_graph_set_landmarks_v1.argtypes = [
            ct.c_void_p, ct.c_size_t, ct.c_void_p, ct.c_size_t]
        library.opennav_tiles_bounds_graph_set_landmarks_v1.restype = ct.c_int32
    if hasattr(library, 'opennav_tiles_v2_begin_v1'):
        library.opennav_tiles_v2_begin_v1.argtypes = [
            ct.c_uint32, ct.c_uint32, ct.POINTER(_Endpoint), ct.c_size_t,
            ct.POINTER(_Endpoint), ct.c_size_t, ct.c_void_p, ct.POINTER(ct.c_void_p),
        ]
        library.opennav_tiles_v2_begin_v1.restype = ct.c_int32
        library.opennav_tiles_v2_add_goal_v1.argtypes = [ct.c_void_p, ct.POINTER(_Page)]
        library.opennav_tiles_v2_add_goal_v1.restype = ct.c_int32
        library.opennav_tiles_v2_solve_bounds_v1.argtypes = [ct.c_void_p]
        library.opennav_tiles_v2_solve_bounds_v1.restype = ct.c_int32
        library.opennav_tiles_v2_add_start_v1.argtypes = [ct.c_void_p, ct.POINTER(_Page)]
        library.opennav_tiles_v2_add_start_v1.restype = ct.c_int32
        library.opennav_tiles_v2_report_v1.argtypes = [ct.c_void_p, ct.POINTER(_ReportV2)]
        library.opennav_tiles_v2_report_v1.restype = ct.c_int32
        library.opennav_tiles_v2_step_core_v1.argtypes = [
            ct.c_void_p, ct.POINTER(_CorePage), ct.c_double, ct.c_double, ct.POINTER(_ReportV2),
        ]
        library.opennav_tiles_v2_step_core_v1.restype = ct.c_int32
        library.opennav_tiles_v2_step_full_v1.argtypes = [
            ct.c_void_p, ct.POINTER(_Page), ct.POINTER(_ReportV2),
        ]
        library.opennav_tiles_v2_step_full_v1.restype = ct.c_int32
        library.opennav_tiles_v2_free_v1.argtypes = [ct.c_void_p]
        library.opennav_tiles_v2_free_v1.restype = None
    if hasattr(library, 'opennav_tiles_v2_reset_v1'):
        library.opennav_tiles_v2_reset_v1.argtypes = [
            ct.c_void_p, ct.c_uint32, ct.c_uint32, ct.POINTER(_Endpoint), ct.c_size_t,
            ct.POINTER(_Endpoint), ct.c_size_t, ct.c_void_p,
        ]
        library.opennav_tiles_v2_reset_v1.restype = ct.c_int32
    if hasattr(library, 'opennav_tiles_bounds_graph_set_traffic_v1'):  # traffic bound deltas (WP-B)
        library.opennav_tiles_bounds_graph_set_traffic_v1.argtypes = [
            ct.c_void_p, ct.c_double, ct.c_double, ct.c_double, ct.c_double, ct.c_double,
            ct.c_void_p, ct.c_size_t, ct.c_void_p, ct.c_void_p, ct.c_size_t]
        library.opennav_tiles_bounds_graph_set_traffic_v1.restype = ct.c_int32
        library.opennav_tiles_bounds_graph_lambda_v1.argtypes = [ct.c_void_p, ct.c_double, ct.c_double, ct.c_void_p]
        library.opennav_tiles_bounds_graph_lambda_v1.restype = ct.c_int32
        library.opennav_tiles_v2_set_traffic_v1.argtypes = [ct.c_void_p, ct.c_double, ct.c_double, ct.c_int32]
        library.opennav_tiles_v2_set_traffic_v1.restype = ct.c_int32
    if hasattr(library, 'opennav_tiles_v2_run_cores_v1'):
        library.opennav_tiles_v2_run_cores_v1.argtypes = [
            ct.c_void_p, ct.c_void_p, ct.c_size_t, ct.c_double, ct.c_double, ct.c_void_p, ct.c_size_t,
            ct.POINTER(ct.c_size_t), ct.POINTER(_ReportV2),
        ]
        library.opennav_tiles_v2_run_cores_v1.restype = ct.c_int32
    if hasattr(library, 'opennav_tiles_v2_stats_v1'):
        library.opennav_tiles_v2_stats_v1.argtypes = [ct.c_void_p, ct.c_void_p, ct.c_size_t]
        library.opennav_tiles_v2_stats_v1.restype = ct.c_size_t
    if hasattr(library, 'opennav_tiles_v2_scratch_bytes_v1'):
        library.opennav_tiles_v2_scratch_bytes_v1.argtypes = [ct.c_void_p]
        library.opennav_tiles_v2_scratch_bytes_v1.restype = ct.c_uint64
    if hasattr(library, 'opennav_tiles_unpack_run_v1'):
        library.opennav_tiles_unpack_run_v1.argtypes = [
            ct.c_void_p, ct.c_void_p, ct.c_size_t, ct.c_double, ct.c_double, ct.c_int32,
            ct.c_void_p, ct.c_void_p, ct.c_void_p, ct.c_void_p, ct.c_void_p, ct.c_size_t,
        ]
        library.opennav_tiles_unpack_run_v1.restype = ct.c_int64
    if hasattr(library, 'opennav_tiles_unpack_blocks_v1'):
        library.opennav_tiles_unpack_blocks_v1.argtypes = [
            ct.c_void_p, ct.c_void_p, ct.c_void_p, ct.c_size_t,  # blocks, lens, block_tile, n_blocks
            ct.c_void_p, ct.c_void_p, ct.c_size_t,  # roots, which, n_roots
            ct.c_double, ct.c_double, ct.c_int32,
            ct.c_void_p, ct.c_void_p, ct.c_void_p, ct.c_void_p, ct.c_void_p, ct.c_void_p,  # outputs, out_end
            ct.c_size_t,
        ]
        library.opennav_tiles_unpack_blocks_v1.restype = ct.c_int64
    if hasattr(library, 'opennav_tiles_unpack_core_v1'):
        library.opennav_tiles_unpack_core_v1.argtypes = [
            ct.c_uint32, ct.c_void_p, ct.c_void_p, ct.c_size_t, ct.c_uint32,
            ct.c_size_t, ct.c_void_p, ct.c_size_t,
        ]
        library.opennav_tiles_unpack_core_v1.restype = ct.c_int32
    if all(hasattr(library, name) for name in _CHUNK_API):
        _declare_chunks(library)
    return library


def _address(array, dtype, size, allow_empty=False):
    if (array.dtype != dtype or array.shape != (size,) or not array.flags.c_contiguous
            or not array.flags.aligned or (not allow_empty and not array.ctypes.data) or not 0 <= size <= NONE32):
        raise TileIntegrityError('invalid tile column for native search')
    return array.ctypes.data if size else (array.ctypes.data or 0)


class _TurnPage:
    """Own copies for raw tiles; zero-copy views for immutable prepared pages."""

    def __init__(self, tile, weights, times=None, *, copy_columns=True, validated=False):
        columns = tile.c
        edges, arcs = tile.n_edges, tile.n_arcs
        slots = edges + tile.n_ghosts
        if copy_columns:
            self.c = {key: columns[key].copy() for key in ('arc_off', 'arc_out', 'dst_tile', 'dst_slot')}
            if times is not None:
                self.c.update({key: columns[key].copy() for key in ('edge_key', 'length_m', 'eta', 'eta_id')})
                self.c['edge_time'] = times
            self.c['weights'] = weights
            self.nbytes = sum(column.nbytes for column in self.c.values())
            self.weights_nbytes = self.nbytes
        else:
            self.c = dict(columns)
            self.c['edge_time'] = times
            self.c['weights'] = weights
            # query-local: the weights and, for a compact page, its widened search columns
            self.weights_nbytes = times.nbytes + weights.nbytes + getattr(tile, 'extra_nbytes', 0)
            self.nbytes = self.weights_nbytes
        offsets, outgoing = self.c['arc_off'], self.c['arc_out']
        heads, head_slots = self.c['dst_tile'], self.c['dst_slot']
        self.page = _Page(tile.id, edges, slots, arcs,
                          _address(offsets, np.int64, slots + 1, allow_empty=not copy_columns),
                          _address(outgoing, np.uint32, arcs, allow_empty=not copy_columns),
                          _address(weights, np.float64, arcs, allow_empty=not copy_columns),
                          _address(heads, np.uint32, edges, allow_empty=not copy_columns),
                          _address(head_slots, np.uint32, edges, allow_empty=not copy_columns))
        if not validated and (not np.isfinite(weights).all() or (weights <= 0).any()):
            raise TileIntegrityError('invalid turn weights for native search')

    def real_turns(self, incoming, outgoing):
        offsets, arcs = self.c['arc_off'], self.c['arc_out']
        eta, eta_id = self.c['eta'], self.c['eta_id']
        result = np.empty(len(incoming))
        for index, (slot, edge) in enumerate(zip(incoming, outgoing)):
            for arc in range(int(offsets[slot]), int(offsets[slot + 1])):
                if arcs[arc] == edge:
                    result[index] = eta[eta_id[arc]]
                    break
            else:
                raise TileIntegrityError('missing turn in native path')
        return result

    def real_turn_one(self, slot, edge):
        offsets, arcs = self.c['arc_off'], self.c['arc_out']
        for arc in range(int(offsets[slot]), int(offsets[slot + 1])):
            if arcs[arc] == edge:
                return float(self.c['eta'][self.c['eta_id'][arc]])
        raise TileIntegrityError('missing turn in native path')


class _QueryCache:
    """The page lifetime and departure are both scoped to a single search.

    With prepared pages the query is registered with the router's `PageCache` while it runs (`close` ends it):
    its pages are pinned against eviction by any thread, and its query-local bytes count against the cache's
    one budget. With a cache shared by thread routers (WP2.2) that budget covers the cache plus every live
    query of every thread; with a router's own cache, as before, the cache plus this query."""

    def __init__(self, router, stream, departure, traffic):
        self.router = router
        self.stream = stream
        self.departure = departure
        self.traffic = traffic
        self.pages = OrderedDict()
        self.resident = 0
        prepared = router.prepared
        self.lru = prepared.cache if prepared is not None else None
        self.lock = self.lru.lock if self.lru is not None else nullcontext()
        if self.lru is not None:
            with self.lock:
                self.lru.queries.append(self)

    def close(self):
        """The query is over: its pages are no longer pinned and its bytes no longer counted."""
        if self.lru is not None:
            with self.lock:
                if self in self.lru.queries:
                    self.lru.queries.remove(self)
                self.pages.clear()
                self.resident = 0
                self.lru.publish()

    def extra_bytes(self):
        """This query's own bytes: its weighted pages, plus decoded pages it holds that the cache does not."""
        prepared = self.router.prepared
        if prepared is None:
            return self.resident
        decoded, sizes = prepared.decoded, prepared.pages
        return self.resident + sum(sizes[o][1] for o in self.pages if o not in decoded)

    _query_extra_bytes = extra_bytes

    def _all_query_bytes(self):
        return self.lru.query_bytes() if self.lru is not None else self.resident

    def _retained_prepared(self):
        with self.lock:
            return self._all_query_bytes() + self.lru.total

    def available_for_prepared(self):
        with self.lock:
            return max(0, self.router.page_budget - self._all_query_bytes())

    def record_peak(self):
        router = self.router
        with self.lock:
            now = self._retained_prepared() if router.prepared is not None else self.resident
            router.peak_page_bytes = max(router.peak_page_bytes, now)
            if router.ledger is not None:
                if self.lru is not None:  # the cache on its own key (once, however many routers share it)
                    self.lru.ledger_update(router.ledger)
                router.ledger.set('pages', id(router), self.extra_bytes())

    def load_core(self, owner):
        prepared = self.router.prepared
        with self.lock:
            hit = prepared.transit_cache.get(('core', owner))
            if hit is not None:  # resident: nothing is admitted or evicted, so the peak and ledger are unchanged
                self.lru.touch_transit(('core', owner))
                prepared.transit_hits += 1
                prepared.adopt_core(owner, hit[1])
                return hit[1]
            size = prepared.transit_entries[owner][0][1]
            if size <= self.router.page_budget:
                self._make_room(size)
        core = prepared.load_core(owner, self.available_for_prepared, pinned=self.pages)
        self.record_peak()
        return core

    def load_unpack(self, owner):
        prepared = self.router.prepared
        size = prepared.transit_entries[owner][1][1]
        with self.lock:
            if ('unpack', owner) not in prepared.transit_cache and size <= self.router.page_budget:
                self._make_room(size)
        unpack = prepared.load_unpack(owner, self.available_for_prepared, pinned=self.pages)
        self.record_peak()
        return unpack

    def admit(self, size):
        """Make room for a small piece of `size` bytes: (bytes available to prepared data, pinned pages).
        Called by `QueryPages` with the cache lock held."""
        if size <= self.router.page_budget:
            self._make_room(size)
        return self.available_for_prepared(), self.pages

    def detail_fetch(self, owner, columns):
        prepared = self.router.prepared

        def fetch(blocks):
            value = prepared.details(owner, columns, blocks, self.admit)
            self.record_peak()
            return value
        return fetch

    def load_unpack_blocks(self, requests):
        value = self.router.prepared.unpack_blocks(requests, self.admit)
        self.record_peak()
        return value

    def _make_room(self, needed, keep=None):
        """Evict prepared entries (never a live query's pages, nor `keep`, the page being admitted) until
        `needed` more bytes fit in the page budget; then, if still short, this query's own oldest weighted
        pages. Other threads' query bytes are theirs to release (when their queries end)."""
        prepared = self.router.prepared
        budget = self.router.page_budget
        pinned = () if keep is None else (keep,)
        with self.lock:
            while self._retained_prepared() + needed > budget:
                target = max(0, budget - self._all_query_bytes() - needed)
                before = prepared.total_resident
                prepared.trim(target, pinned=pinned)
                if self._retained_prepared() + needed <= budget:
                    break
                if self.pages:
                    _, evicted = self.pages.popitem(last=False)
                    self.resident -= evicted.weights_nbytes
                elif prepared.total_resident == before:
                    break
            self.lru.publish()

    def page(self, owner):
        router = self.router
        with self.lock:
            entry = self.pages.get(owner)
            if entry is not None:
                self.pages.move_to_end(owner)
                return entry
        router.page_misses += 1
        if router.prepared is not None:
            prepared = router.prepared
            page_size = prepared.pages[owner][1]
            with self.lock:
                if owner not in prepared.decoded and page_size <= router.page_budget:
                    self._make_room(page_size)
            columns = prepared.load(self.stream, owner, self.available_for_prepared, pinned=self.pages)
            self.record_peak()
            use_native_reweight = hasattr(router.library, 'opennav_tiles_reweight_v1')
            tile, times, weights = prepared.reweight(
                owner, columns, self.departure, self.traffic,
                library=router.library if use_native_reweight else None,
                details=self.detail_fetch(owner, columns) if prepared.compact else None,
            )
            entry = _TurnPage(tile, weights, times, copy_columns=False, validated=use_native_reweight)
            with self.lock:
                min_needed = entry.weights_nbytes + (0 if owner in prepared.decoded else page_size)
                if min_needed <= router.page_budget:
                    # Keep the decoded page while making room for its weights: evicting it here made the page
                    # unretainable, so every later lookup in this query re-read it (seen at 1,667 tiles with the
                    # transit LRU filling the budget: up to 114 reads of one 1.1 MB page per query).
                    self._make_room(min_needed, keep=owner)
                    min_needed = entry.weights_nbytes + (0 if owner in prepared.decoded else page_size)
                    if self._retained_prepared() + min_needed <= router.page_budget:
                        self.pages[owner] = entry
                        self.resident += entry.weights_nbytes
                        self.lru.publish()
                        self.record_peak()
            return entry
        with router.cache.acquire(owner) as tile:
            entry = _TurnPage(tile, tile.derive(router.params, self.departure, self.traffic)['arc_w'])
        while self.pages and self.resident + entry.nbytes > router.page_budget:
            self.resident -= self.pages.popitem(last=False)[1].nbytes
        if entry.nbytes <= router.page_budget:
            self.pages[owner] = entry
            self.resident += entry.nbytes
            self.record_peak()
        return entry

    @contextmanager
    def details(self, owner):
        if self.router.prepared is not None:
            entry = self.page(owner)
            yield entry.c, entry.c['edge_time'], entry.real_turns
        else:
            params = self.router.params
            with self.router.cache.acquire(owner) as tile:
                times = tile.derive(params, self.departure, self.traffic)['edge_time']
                yield tile.c, times, lambda incoming, outgoing: tile.shell(params).turn_costs(
                    incoming, outgoing, routing=False)


# Counters of the last v2 query (`opennav_tiles_v2_stats_v1`), in the kernel's order.
KERNEL_STATS = ('groups_settled', 'bound_arcs', 'core_sweeps', 'full_sweeps', 'exit_scans', 'key_resolutions',
                'labels', 'expansions', 'ghost_reuses')


class _Workspace:
    """A native search state (`QueryV2`) kept between queries of one thread (`opennav_tiles_v2_reset_v1`): a new
    query undoes only what the last one touched instead of allocating and zeroing per-tile and per-group arrays.
    Freed when the thread or the router goes away, or after an error the kernel did not return normally from."""

    def __init__(self, library):
        self.library = library
        self.handle = ct.c_void_p()
        self.reusable = hasattr(library, 'opennav_tiles_v2_reset_v1')
        self._fin = weakref.finalize(self, _Workspace._free, library, self.handle)

    @staticmethod
    def _free(library, handle):
        if handle.value:
            library.opennav_tiles_v2_free_v1(handle)
            handle.value = None

    def release(self):
        _Workspace._free(self.library, self.handle)


_SCRATCH_BASIS = 'nbytes (native search-state capacities held now, per workspace; unpack and sweep buffers)'


def _owns_snap(snap_pages):
    """True unless `snap_pages` uses another reader's LRU (`NativeSnapPages(share=...)`)."""
    return getattr(snap_pages, 'owner', snap_pages) is snap_pages


def _return_budget(cache, nbytes):
    """A thread router on a shared page cache went away: its own LRUs' share returns to the cache budget."""
    with cache.lock:
        cache.budget += nbytes


def _check(status, limit):
    if status == -2:
        raise SearchLimitError(f'query exceeded {limit} states')
    if status == -3:
        raise NoRouteError('no route found between origin and destination')
    if status:
        raise TileIntegrityError(f'invalid native tile search data (status {status})')


class NativeTileRouter(TileRouter):
    """Same route/search interface as TileRouter. One worker per instance; fixed Params."""

    def __init__(self, store, params=None, *, library=None, cache_bytes=150_000_000, pages=None, share=None,
                 shared_cache=False, **kwargs):
        """`share`: another `NativeTileRouter` on the same package and sidecar (see `thread_router`); this one then
        uses its bound graph, landmarks and weak components (read-only, never copied) instead of loading its
        own, and `cache_bytes` covers only this router's own caches. `shared_cache` (with `share`): also use
        `share`'s page cache and its budget (WP2.2), and `share`'s snap LRU when both read snap.bin v2 (review
        2 WP-C); this router's own LRUs (a v1 snap LRU, the raw tile cache, if any) are then taken out of that
        budget, so all of them together stay within `share`'s `cache_bytes`."""
        if shared_cache and (share is None or share.prepared is None):
            raise ValueError('shared_cache needs share, a router with prepared pages')
        raw_bytes = min(int(cache_bytes) // 4, max(tile['bytes'] for tile in store.tiles) * 3)
        super().__init__(store, params, cache_bytes=raw_bytes, **kwargs)
        self._lock = threading.RLock()  # one thread at a time per router; other routers run in parallel
        self._init_args = dict(library=library, pages=pages, cache_bytes=int(cache_bytes), kwargs=dict(kwargs))
        self.prepared = None
        self.page_budget = int(cache_bytes) - raw_bytes
        if not (0 <= self.max_states <= NONE32 and store.n_tiles < NONE32 and self.cache.max_bytes >= 0):
            raise ValueError('invalid state limit, tile count or cache size')
        self.library = _library(library or tile_library_path())
        if share is not None and (share.store is not store or share.prepared is None or pages is None
                                  or Path(pages).resolve() != share.prepared.directory.resolve()
                                  or share.params != self.params):
            raise ValueError('share needs a router on the same store, sidecar and parameters')
        self.shared_with = share
        own_budget = self.page_budget
        prepared = (QueryPages(store, pages, self.params, own_budget, library=self.library, profile=self.profile,
                               share=share.prepared if share is not None else None, share_cache=shared_cache)
                    if pages is not None else None)
        if prepared is not None and not shared_cache:
            prepared.cache.budget = own_budget
        self.prepared = prepared
        self.shares_cache = bool(shared_cache)
        if self.prepared and self.snap_mode == 'oracle':  # WP3: snap blocks (v2: native, GIL released)
            from .snap_pages import open_snap_pages
            self.snap_pages = open_snap_pages(self, pages, raw_bytes,
                                              share=share.snap_pages if shared_cache else None)
            if self.snap_pages is not None and not shared_cache:
                # the raw tile cache is unused; the snap LRU is capped (8 MB)
                self.cache.max_bytes = 0
                self.page_budget += raw_bytes - self.snap_pages.budget
            elif self.snap_pages is not None:
                self.cache.max_bytes = 0
        if shared_cache:
            # one budget: this router's own LRUs (snap blocks, raw tiles) come out of the shared page budget
            sp = self.snap_pages
            self._own_bytes = self.cache.max_bytes + (sp.budget if sp is not None and _owns_snap(sp) else 0)
            with self.prepared.cache.lock:
                if self.prepared.cache.budget - self._own_bytes < 0:
                    raise ValueError('the shared page budget has no room for another thread router')
                self.prepared.cache.budget -= self._own_bytes
            weakref.finalize(self, _return_budget, self.prepared.cache, self._own_bytes)
        if self.prepared and self.prepared.bound_bytes and share is None:  # a shared graph is charged once
            # what the loaded graph holds (the Rust copy, its landmark table included), as the `overlay` ledger
            # line reports it; not bounds.bin's size plus landmarks.bin's, which counted landmarks twice and f64
            # weights the f32 graph does not keep
            self.page_budget -= self.prepared.bound_memory_bytes
            self.library.opennav_tiles_bounds_v1.argtypes = [ct.c_void_p, ct.c_void_p, ct.c_size_t,
                                                            ct.c_void_p, ct.c_size_t]
            self.library.opennav_tiles_bounds_v1.restype = ct.c_int32
        self._use_v2 = bool(self.prepared is not None and hasattr(self.library, 'opennav_tiles_v2_begin_v1'))
        if self.ledger is not None:
            self._register_native_ledger()
        self._unpack_buf = np.empty(1024, dtype=np.uint32)
        self._swept_buf = np.empty(4096, dtype=np.uint32)
        self._run_buffers = self._new_run_buffers(1024)
        self._tile_buf = np.empty(1024, dtype=np.uint32)
        self.last_sweeps = self.last_expansions = 0
        self.unreachable_pruned = 0  # trips refused by the weak component test, before any search
        self._workspaces = threading.local()
        self.last_kernel_stats = {}
        self.peak_page_bytes = self.page_misses = 0
        self.last_scratch_bytes = self.peak_scratch_bytes = 0
        if self.ledger is not None:
            self.ledger.gauge('scratch', (id(self), 'unpack_buf'), lambda: (
                self._unpack_buf.nbytes + self._swept_buf.nbytes + self._tile_buf.nbytes
                + sum(b.nbytes for b in self._run_buffers[0])),
                basis=_SCRATCH_BASIS)

    @property
    def page_budget(self):
        """Bytes for prepared pages: the budget of this router's page cache (shared by thread routers made
        with `shared_cache=True`), or, without prepared pages, this router's own."""
        prepared = self.__dict__.get('prepared')
        return prepared.cache.budget if prepared is not None else self._page_budget

    @page_budget.setter
    def page_budget(self, value):
        prepared = self.__dict__.get('prepared')
        if prepared is not None:
            prepared.cache.budget = int(value)
        else:
            self._page_budget = int(value)

    def _register_native_ledger(self):
        led, key, prepared = self.ledger, id(self), self.prepared
        sp = self.snap_pages
        if sp is not None and not _owns_snap(sp):
            # a shared snap LRU and its fixed part are counted once, on the owner's lines (this drops the gauge
            # `TileRouter._register_ledger` made for this router's own LRU)
            led.release('snap_index', (key, 'pages'))
            sp = None
        else:
            led.gauge('snap_index', (key, 'pages'), lambda: self.snap_pages.resident if self.snap_pages else 0)
        if sp is not None and getattr(sp, 'native', False):
            # the v2 reader's fixed part, one per router: Rust's block directory (48 B a tile) and extents (32 B a
            # tile), plus the Python side's extents copy and answer buffers (its LRU is the 'pages' gauge)
            fixed = len(sp.entries) * (48 + 32) + sum(
                getattr(getattr(sp, name, None), 'nbytes', 0) for name in ('_extents', '_edges', '_owners'))
            led.set('snap_index', (key, 'snapper'), fixed,
                    basis='model(48+32 B per tile in Rust) + nbytes(extents, buffers)')
        if prepared is not None:
            prepared.cache.ledger_update(led)
            if prepared.bound_bytes and self.shared_with is None:  # shared: counted on the owner's line
                # One copy of the bound graph (WP1.1): the Rust `BoundsGraph` with its landmark table, as the
                # library reports it (or the Python arrays without the v2 kernel); plus the weak component table.
                comp = prepared.components.nbytes if prepared.components is not None else 0
                led.set('overlay', key, prepared.bound_memory_bytes + comp,
                        basis='rust bound graph bytes (incl. landmarks) + component table nbytes')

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

    def _run_store(self, handle, report, cache, alpha, beta, touched):
        """`_run_v2` with the native chunk store: the kernel sweeps, reading and admitting missing search cores
        itself, until the search ends or reaches a tile without a core (stepped here from its full page)."""
        prepared, lib = self.prepared, self.library
        store, ctx = prepared.chunks.handle, prepared._ctx
        ctx_addr, report_addr = ct.addressof(ctx), ct.addressof(report)
        swept, count = self._swept_buf, ct.c_size_t()
        core_size = prepared.core_size

        def run():
            ctx.own_weighted = cache.resident
            status = lib.opennav_tiles_v2_run_store_v1(handle, store, ctx_addr, alpha, beta, swept.ctypes.data,
                                                      len(swept), ct.byref(count), report_addr)
            n = count.value
            if n:
                touched.update(swept[:n].tolist())
                self.last_sweeps += n
            return status

        while report.next != NONE32:
            status = prepared.call_chunks(run, cache.admit)
            cache.record_peak()
            _check(status, self.max_states)
            owner = report.next
            if owner == NONE32 or core_size[owner]:
                continue  # done, or `swept` was full
            touched.add(owner)
            entry = cache.page(owner)
            _check(lib.opennav_tiles_v2_step_full_v1(handle, ct.byref(entry.page), ct.byref(report)), self.max_states)
            del entry
            self.last_sweeps += 1
        return len(touched)

    def _run_v2(self, handle, report, cache, alpha, beta, touched):
        prepared = self.prepared
        lib = self.library
        if prepared.chunks is not None:
            return self._run_store(handle, report, cache, alpha, beta, touched)
        table = prepared.core_table if hasattr(lib, 'opennav_tiles_v2_run_cores_v1') else None
        swept, count = self._swept_buf, ct.c_size_t()
        while report.next != NONE32:
            if table is not None:
                # resident cores: sweep in Rust until a tile needs loading (or the search ends). The table is
                # this router's; cores other threads evict meanwhile leave it when the call returns.
                with prepared.native_cores():
                    status = lib.opennav_tiles_v2_run_cores_v1(
                        handle, table, len(table), alpha, beta, swept.ctypes.data, len(swept), ct.byref(count),
                        ct.byref(report))
                _check(status, self.max_states)
                n = count.value
                if n:
                    done = swept[:n].tolist()
                    touched.update(done)
                    self.last_sweeps += n
                    prepared.touch_cores(done)  # the same recency updates as one `load_core` hit per sweep
                    if n == len(swept) or report.next == NONE32:
                        continue
            owner = report.next
            touched.add(owner)
            if prepared.has_transit(owner):
                core = cache.load_core(owner)
                _check(lib.opennav_tiles_v2_step_core_v1(
                    handle, ct.byref(core.page), alpha, beta, ct.byref(report)), self.max_states)
                del core
            else:
                entry = cache.page(owner)
                _check(lib.opennav_tiles_v2_step_full_v1(
                    handle, ct.byref(entry.page), ct.byref(report)), self.max_states)
                del entry
            self.last_sweeps += 1
        return len(touched)

    def _workspace(self):
        '''This thread's native search state (`_Workspace`): reused query after query, one per thread.'''
        ws = getattr(self._workspaces, 'ws', None)
        if ws is None:
            ws = self._workspaces.ws = _Workspace(self.library)
        return ws

    def _note_kernel_stats(self, handle):
        fn = getattr(self.library, 'opennav_tiles_v2_stats_v1', None)
        if fn is not None:
            values = (ct.c_uint64 * len(KERNEL_STATS))()
            fn(handle, values, len(values))
            self.last_kernel_stats = dict(zip(KERNEL_STATS, values))

    def _note_scratch(self, handle):
        '''Native search state of the query that just ended: what this thread's workspace holds until the next
        query starts and trims it (labels beyond 4 MB, per-tile state). The ledger line is the current value, so
        it falls after a large query; the ledger keeps the peak of the total itself. `peak_scratch_bytes` is the
        high-water mark (reported in the router stats).'''
        fn = getattr(self.library, 'opennav_tiles_v2_scratch_bytes_v1', None)
        if fn is None:
            return
        now = int(fn(handle))
        self.last_scratch_bytes = now
        self.peak_scratch_bytes = max(self.peak_scratch_bytes, now)
        if self.ledger is not None:
            self.ledger.set('scratch', (id(self), 'native'), now, basis=_SCRATCH_BASIS)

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

    # ------------------------------------------------------------------ threads (WP2.2)
    def thread_router(self, cache_bytes=None, *, shared_cache=False, **overrides):
        """A router for another thread: same package, sidecar, parameters and options, sharing this router's
        bound graph, landmarks and weak components (immutable after load; nothing is copied), with its own
        snap and tile caches and its own search workspace. Native calls release the GIL, so N thread routers
        route in parallel in one process. A router itself is used by one thread at a time (calls from a second
        thread wait), so give each thread its own.

        Page cache: by default its own, budgeted by `cache_bytes` (default: this router's), so N threads hold N
        budgets. With `shared_cache=True` it uses the owner's page cache (decoded pages, search cores, unpack
        and detail blocks: one LRU, thread-safe), and its snap LRU comes out of the owner's budget: all routers
        together stay within the owner's `cache_bytes` (WP2.2). `cache_bytes` then only sizes its snap LRU."""
        args = self._init_args
        kwargs = dict(args['kwargs'], **overrides)
        owner = self.shared_with or self
        return NativeTileRouter(self.store, self.params, library=args['library'], pages=args['pages'],
                                cache_bytes=args['cache_bytes'] if cache_bytes is None else int(cache_bytes),
                                share=owner, shared_cache=shared_cache, **kwargs)

    def route(self, origin, destination, departure, traffic: bool = True) -> TileRoute:
        with self._lock:
            return super().route(origin, destination, departure, traffic)

    def snap(self, lat: float, lon: float, allow_highway: bool = False) -> TileSnap:
        with self._lock:
            return super().snap(lat, lon, allow_highway)

    def search(self, src: TileSnap, dst: TileSnap, departure: datetime | None, traffic: bool = True) -> TileRoute:
        with self._lock:
            return self._search_locked(src, dst, departure, traffic)

    def _search_locked(self, src, dst, departure, traffic):
        self.last_sweeps = self.last_expansions = 0
        components = self.prepared.components if self.prepared is not None else None
        if components is not None and components.disjoint([(r.tile, r.local) for r, _ in src.edges],
                                                           [(r.tile, r.local) for r, _ in dst.edges]):
            # different weak components: no route exists (exact; see native_pages._tile_components). The same
            # error as a search that runs out, without reading a page or settling the bound graph.
            self.unreachable_pruned += 1
            raise NoRouteError('no route found between origin and destination')
        if traffic and departure is None:
            departure = datetime.now()
        cache = _QueryCache(self, None, departure, traffic)
        try:
            if self._use_v2:
                return self.path_guard(self._search_v2(src, dst, cache))
            return self.path_guard(self._search(src, dst, cache))
        finally:
            cache.close()
            if self.prepared is not None:
                self.prepared.flush_io()
            if self.ledger is not None:  # query-local weighted pages are dropped with `cache`
                self.ledger.set('pages', id(self), 0)
                if self.prepared is not None:
                    self.prepared.cache.ledger_update(self.ledger)

    def _search_v2(self, src, dst, cache):
        starts = self._endpoints(src, cache)
        targets = self._endpoints(dst, cache)
        prepared = self.prepared
        lib = self.library
        _, _, alpha, beta, has_traffic = prepared.peak_scalars(cache.departure, cache.traffic)
        report = _ReportV2()
        bounds_ptr = prepared.bounds_handle if prepared.bounds_handle is not None else None
        touched = set()
        workspace = self._workspace()
        handle = workspace.handle
        keep = False
        try:
            if handle.value:  # reuse this thread's search state (O(touched) reset, no allocation)
                _check(lib.opennav_tiles_v2_reset_v1(
                    handle, self.store.n_tiles, self.max_states, starts, len(starts), targets, len(targets),
                    bounds_ptr), self.max_states)
            else:
                _check(lib.opennav_tiles_v2_begin_v1(
                    self.store.n_tiles, self.max_states, starts, len(starts), targets, len(targets),
                    bounds_ptr, ct.byref(handle)), self.max_states)
            goal_tiles = []
            seen_goal = set()
            for point in targets:
                if point.tile not in seen_goal:
                    seen_goal.add(point.tile)
                    goal_tiles.append(point.tile)
            for owner in goal_tiles:
                entry = cache.page(owner)
                _check(lib.opennav_tiles_v2_add_goal_v1(handle, ct.byref(entry.page)), self.max_states)
                del entry
            if bounds_ptr is not None:
                if has_traffic and prepared.bounds_traffic:  # the bound graph's deltas for this minute
                    _check(lib.opennav_tiles_v2_set_traffic_v1(handle, alpha, beta, 1), self.max_states)
                _check(lib.opennav_tiles_v2_solve_bounds_v1(handle), self.max_states)
            start_tiles = []
            seen_start = set()
            for point in starts:
                if point.tile not in seen_start:
                    seen_start.add(point.tile)
                    start_tiles.append(point.tile)
            for owner in start_tiles:
                entry = cache.page(owner)
                _check(lib.opennav_tiles_v2_add_start_v1(handle, ct.byref(entry.page)), self.max_states)
                del entry
            _check(lib.opennav_tiles_v2_report_v1(handle, ct.byref(report)), self.max_states)
            if report.next != NONE32:
                touched.update(start_tiles)
                touched.update(goal_tiles)
                self._run_v2(handle, report, cache, alpha, beta, touched)
            elif report.length > 1:
                touched.update(start_tiles)
                touched.update(goal_tiles)
            self.last_expansions = report.expansions
            # (tile, local, slot, kind) per step, copied out before the handle (which owns the path) is freed
            steps = np.ctypeslib.as_array(ct.cast(report.path, ct.POINTER(ct.c_uint32)),
                                          shape=(report.length * 4,)).reshape(-1, 4).copy()
            cost = report.cost
            states = report.states
            keep = True
        except (SnapError, SearchLimitError):
            keep = True  # the kernel returned normally (no route, state limit): its state is consistent
            raise
        finally:
            if handle.value:
                self._note_scratch(handle)
                self._note_kernel_stats(handle)
                if not (keep and workspace.reusable):
                    workspace.release()
        first, last = (int(steps[0, 0]), int(steps[0, 1])), (int(steps[-1, 0]), int(steps[-1, 1]))
        start = next(point.fraction for point in starts if first == (point.tile, point.local))
        end = next(point.fraction for point in targets if last == (point.tile, point.local))
        refs, distance, duration = self._unpack_v2(steps, start, end, cache, alpha, beta, has_traffic)
        return TileRoute(distance, duration, cost, refs, start, end, len(touched), states)

    def _unpack_v2(self, steps, start, end, cache, alpha, beta, has_traffic):
        """Expand the path one run of consecutive same-tile, same-kind steps at a time. Per-edge values and
        their order are exactly those of a step-by-step expansion, so the sums are bit-identical."""
        lib = self.library
        has_native_unpack = hasattr(lib, 'opennav_tiles_unpack_core_v1')
        has_run = hasattr(lib, 'opennav_tiles_unpack_run_v1')
        tile_chunks, local_chunks, key_chunks = [], [], []  # the path's edges, as arrays (`EdgeList`)
        len_chunks = []
        time_chunks = []
        turn_chunks = []
        unpack_local_cache = {}
        n = len(steps)
        tiles, kinds = steps[:, 0], steps[:, 3]
        cuts = np.flatnonzero((tiles[1:] != tiles[:-1]) | (kinds[1:] != kinds[:-1])) + 1
        bounds = [0, *cuts.tolist(), n]
        if self.prepared.chunks is not None:
            return self._unpack_v2_store(steps, bounds, start, end, cache, alpha, beta, has_traffic)
        compact_runs = compact_out = None
        if self.prepared.compact:
            # compact sidecar: all core runs of the path expanded in one native call, from only the unpack
            # blocks holding their core arcs (roots); {run start: (first, end) output index}
            compact_runs, compact_out = self._unpack_compact(steps, bounds, cache, alpha, beta, has_traffic)

        for a, b in zip(bounds[:-1], bounds[1:]):
            owner = int(tiles[a])
            locs = steps[a:b, 1].astype(np.int64)
            if kinds[a] == 0:
                entry = cache.page(owner)
                cols = entry.c
                tile_chunks.append(np.full(b - a, owner, dtype=np.int64))
                local_chunks.append(locs)
                key_chunks.append(cols['edge_key'][locs])
                len_chunks.append(cols['length_m'][locs].astype(np.float64))
                time_chunks.append(cols['edge_time'][locs].astype(np.float64))
                turns = np.empty(b - a, dtype=np.float64)
                prev = steps[a - 1:b - 1, 2].tolist() if a else [NONE32, *steps[a:b - 1, 2].tolist()]
                for j, (slot, local) in enumerate(zip(prev, locs.tolist())):
                    turns[j] = 0.0 if a + j == 0 else entry.real_turn_one(slot, local)
                turn_chunks.append(turns)
            elif compact_runs is not None:
                lo, hi = compact_runs[a]
                tile_chunks.append(np.full(hi - lo, owner, dtype=np.int64))
                local_chunks.append(compact_out[0][lo:hi])
                key_chunks.append(compact_out[1][lo:hi])
                len_chunks.append(compact_out[2][lo:hi])
                time_chunks.append(compact_out[3][lo:hi])
                turn_chunks.append(compact_out[4][lo:hi])
            else:
                ucols = unpack_local_cache.get(owner)
                if ucols is None:
                    ucols = cache.load_unpack(owner)
                    unpack_local_cache[owner] = ucols
                native = getattr(ucols, 'native', None) if has_run else None
                if native is not None:
                    run = self._unpack_run(native, steps[a:b, 1], alpha, beta, has_traffic)
                    tile_chunks.append(np.full(len(run[0]), owner, dtype=np.int64))
                    local_chunks.append(run[0])
                    key_chunks.append(run[1])
                    len_chunks.append(run[2])
                    time_chunks.append(run[3])
                    turn_chunks.append(run[4])
                    continue
                tree_left = ucols['tree_left']
                tree_right = ucols['tree_right']
                roots = ucols['root_tree'][locs].tolist()
                if has_native_unpack:
                    tw, nt, nl = tree_left.dtype.itemsize, len(tree_left), len(ucols['leaf_edge'])
                    parts = []
                    for root in roots:
                        while True:
                            buf = self._unpack_buf
                            got = lib.opennav_tiles_unpack_core_v1(
                                root, tree_left.ctypes.data, tree_right.ctypes.data, nt, tw, nl,
                                buf.ctypes.data, len(buf))
                            if got == -4:
                                self._unpack_buf = np.empty(len(buf) * 2, dtype=np.uint32)
                                continue
                            if got < 0:
                                raise TileIntegrityError(f'invalid transit unpack tree (status {got})')
                            parts.append(buf[:got].copy())
                            break
                    leaves = np.concatenate(parts) if len(parts) > 1 else parts[0]
                else:
                    sentinel = 65535 if tree_left.dtype == np.uint16 else NONE32
                    out = []
                    for root in roots:
                        stack = [root]
                        while stack:
                            tid = stack.pop()
                            left = int(tree_left[tid])
                            right = int(tree_right[tid])
                            if left == sentinel:
                                out.append(right)
                            else:
                                stack.append(right)
                                stack.append(left)
                    leaves = np.asarray(out, dtype=np.uint32)

                te = ucols['leaf_edge'][leaves]
                tile_chunks.append(np.full(len(te), owner, dtype=np.int64))
                local_chunks.append(ucols['t_local'][te])
                key_chunks.append(ucols['t_key'][te])
                len_chunks.append(ucols['t_length'][te])
                if has_traffic:
                    f = np.clip(1.0 + ucols['t_u'][te] * (alpha + ucols['t_krad'][te] * beta), 0.8, 4.0)
                    time_chunks.append(ucols['t_free'][te] * f)
                else:
                    time_chunks.append(ucols['t_free'][te])
                turn_chunks.append(ucols['eta'][ucols['leaf_eta_id'][leaves]])

        refs = EdgeList(*(np.concatenate([c.astype(t, copy=False) for c in chunks])
                          for chunks, t in ((tile_chunks, np.int64), (local_chunks, np.int64),
                                            (key_chunks, np.uint64))))
        count = len(refs)
        fractions = traversed_fractions(count, start, end)
        arr_len = np.concatenate(len_chunks) * fractions
        arr_time = np.concatenate(time_chunks) * fractions
        arr_turn = np.concatenate(turn_chunks)
        return refs, float(arr_len.sum()), float((arr_time + arr_turn).sum())

    def _unpack_v2_store(self, steps, bounds, start, end, cache, alpha, beta, has_traffic):
        """`_unpack_v2` with the native chunk store: every core step of the path expanded in one call (cores and
        unpack blocks read and checked there); full steps (endpoint tiles, tiles without a core) as before. The
        per-edge values and their order are the same, so the sums are bit-identical."""
        kinds = steps[:, 3]
        out = ends = None
        if (kinds != 0).any():
            prepared, lib = self.prepared, self.library
            store, ctx = prepared.chunks.handle, prepared._ctx
            flat = np.ascontiguousarray(steps, dtype=np.uint32)
            ends = np.empty(len(steps), dtype=np.uint32)
            while True:
                (buffers, pointers), tile_buf = self._run_buffers, self._tile_buf
                capacity = len(buffers[0])
                n = prepared.call_chunks(lambda: lib.opennav_chunks_unpack_v1(
                    store, ct.addressof(ctx), flat.ctypes.data, len(steps), alpha, beta, int(bool(has_traffic)),
                    tile_buf.ctypes.data, *pointers, ends.ctypes.data, capacity), cache.admit)
                if n == -4:
                    self._run_buffers = self._new_run_buffers(4 * capacity)
                    self._tile_buf = np.empty(4 * capacity, dtype=np.uint32)
                    continue
                if n < 0:
                    raise TileIntegrityError(f'invalid transit unpack data (status {n})')
                break
            cache.record_peak()
            out = (tile_buf[:n].astype(np.int64),) + tuple(column[:n].copy() for column in buffers)
        chunks = ([], [], [], [], [], [])  # tile, local, key, length, time, turn
        pending = None  # output range of consecutive core runs (contiguous: the outputs are in path order)
        for a, b in zip(bounds[:-1], bounds[1:]):
            if kinds[a] != 0:
                lo, hi = int(ends[a - 1]) if a else 0, int(ends[b - 1])
                pending = (pending[0] if pending else lo, hi)
                continue
            if pending:
                for column, values in zip(chunks, out):
                    column.append(values[pending[0]:pending[1]])
                pending = None
            owner = int(steps[a, 0])
            locs = steps[a:b, 1].astype(np.int64)
            entry = cache.page(owner)
            cols = entry.c
            chunks[0].append(np.full(b - a, owner, dtype=np.int64))
            chunks[1].append(locs)
            chunks[2].append(cols['edge_key'][locs])
            chunks[3].append(cols['length_m'][locs].astype(np.float64))
            chunks[4].append(cols['edge_time'][locs].astype(np.float64))
            turns = np.empty(b - a, dtype=np.float64)
            prev = steps[a - 1:b - 1, 2].tolist() if a else [NONE32, *steps[a:b - 1, 2].tolist()]
            for j, (slot, local) in enumerate(zip(prev, locs.tolist())):
                turns[j] = 0.0 if a + j == 0 else entry.real_turn_one(slot, local)
            chunks[5].append(turns)
        if pending:
            for column, values in zip(chunks, out):
                column.append(values[pending[0]:pending[1]])
        refs = EdgeList(*(np.concatenate([c.astype(t, copy=False) for c in column])
                          for column, t in ((chunks[0], np.int64), (chunks[1], np.int64), (chunks[2], np.uint64))))
        count = len(refs)
        fractions = traversed_fractions(count, start, end)
        arr_len = np.concatenate(chunks[3]) * fractions
        arr_time = np.concatenate(chunks[4]) * fractions
        arr_turn = np.concatenate(chunks[5])
        return refs, float(arr_len.sum()), float((arr_time + arr_turn).sum())

    def _unpack_run(self, native, locs, alpha, beta, has_traffic):
        """One native call per run of core steps: (local ids, keys, lengths, times, turns) in path order,
        copied out of buffers reused across calls."""
        locs = np.ascontiguousarray(locs, dtype=np.uint32)
        while True:
            buffers, pointers = self._run_buffers
            capacity = len(buffers[0])
            n = self.library.opennav_tiles_unpack_run_v1(
                ct.byref(native), locs.ctypes.data, len(locs), alpha, beta, int(bool(has_traffic)),
                *pointers, capacity)
            if n == -4:
                self._run_buffers = self._new_run_buffers(4 * capacity)
                continue
            if n < 0:
                raise TileIntegrityError(f'invalid transit unpack data (status {n})')
            return tuple(column[:n].copy() for column in buffers)

    def _unpack_compact(self, steps, bounds, cache, alpha, beta, has_traffic):
        """Every core run of a path from a compact sidecar, in one native call: ({run start step: (first, end)
        index into the outputs}, (local ids, keys, lengths, times, turns)). Per-edge values are those of
        `_unpack_run`, in the same order."""
        tiles, kinds = steps[:, 0], steps[:, 3]
        runs, wanted = [], {}
        for a, b in zip(bounds[:-1], bounds[1:]):
            if kinds[a] == 0:
                continue
            owner = int(tiles[a])
            entry = wanted.get(owner)
            if entry is None:
                entry = wanted[owner] = [cache.load_core(owner), set()]
            core = entry[0]
            roots = steps[a:b, 1].astype(np.uint32)
            which = np.searchsorted(core.ub_root, roots, side='right') - 1
            if int(which.min()) < 0 or int(which.max()) >= len(core.ub_size):
                raise TileIntegrityError(f'transit unpack {owner}: core arc outside the block directory')
            entry[1].update(np.unique(which).tolist())
            runs.append((a, owner, roots, which))
        if not runs:
            return {}, None
        requests = [(owner, core, sorted(blocks)) for owner, (core, blocks) in wanted.items()]
        loaded = cache.load_unpack_blocks(requests)
        arrays, block_tile, first_index = [], [], {}
        for owner, _, blocks in requests:
            first_index[owner] = (len(arrays), np.asarray(blocks, dtype=np.int64))
            for block in blocks:
                arrays.append(loaded[(owner, block)])
                block_tile.append(owner)
        roots = np.concatenate([run[2] for run in runs])
        which = np.concatenate([first_index[owner][0] + np.searchsorted(first_index[owner][1], w)
                                for _, owner, _, w in runs]).astype(np.uint32)
        ptrs = np.array([array.ctypes.data for array in arrays], dtype=np.uintp)
        lens = np.array([len(array) for array in arrays], dtype=np.uintp)
        tile_of = np.array(block_tile, dtype=np.uint32)
        ends = np.empty(len(roots), dtype=np.uint32)
        while True:
            buffers, pointers = self._run_buffers
            capacity = len(buffers[0])
            n = self.library.opennav_tiles_unpack_blocks_v1(
                ptrs.ctypes.data, lens.ctypes.data, tile_of.ctypes.data, len(arrays), roots.ctypes.data,
                which.ctypes.data, len(roots), alpha, beta, int(bool(has_traffic)), *pointers, ends.ctypes.data,
                capacity)
            if n == -4:
                self._run_buffers = self._new_run_buffers(4 * capacity)
                continue
            if n < 0:
                raise TileIntegrityError(f'invalid transit unpack block (status {n})')
            break
        out = tuple(column[:n].copy() for column in buffers)
        spans, at, done = {}, 0, 0
        for a, _, run_roots, _ in runs:
            done += len(run_roots)
            end = int(ends[done - 1])
            spans[a] = (at, end)
            at = end
        del arrays, loaded
        return spans, out

    @staticmethod
    def _new_run_buffers(capacity):
        buffers = (np.empty(capacity, np.uint32), np.empty(capacity, np.uint64), np.empty(capacity),
                   np.empty(capacity), np.empty(capacity))
        return buffers, tuple(column.ctypes.data for column in buffers)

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
                    incoming = np.array([steps[index - 1][2] for index in entering])
                    turns[entering] = real_turns(incoming, local[skip:])
            del columns, edge_time, real_turns
        return refs, float(lengths.sum()), float((times + turns).sum())
