"""Opt-in, single-threaded native summary router for a prebuilt metro. No downloads."""
from __future__ import annotations

import argparse
import ctypes as ct
import sys
import weakref
from datetime import datetime
from pathlib import Path
from time import perf_counter

import numpy as np

from . import params_key
from .graph import RoadGraph
from .profile import CostModel, _vec
from .search import Path as RoutePath, Router, traversed_fractions
from .summary import SummaryError, _point


_MAX_SNAP_FRACTION = 1.0 + 8 * sys.float_info.epsilon


class _Endpoint(ct.Structure):
    _fields_ = [('edge', ct.c_uint32), ('cost', ct.c_double), ('fraction', ct.c_double)]


class _Answer(ct.Structure):
    _fields_ = [('cost', ct.c_double), ('expansions', ct.c_uint64)]


class _Traffic(ct.Structure):
    _fields_ = [('features', ct.c_void_p), ('am', ct.c_double), ('pm', ct.c_double), ('direction', ct.c_double)]


def _features(model):
    probe = datetime(2026, 11, 18, 8, 15)
    reference = model.edge_times(probe)
    if getattr(model, '_geo_cache', None) is None:
        return None
    inbound, distance = model._geo_cache
    density = _vec(model.p.class_weight)[model.g.cls] * model.urban()
    falloff = np.exp(-distance / model.p.core_falloff_km)
    features = np.column_stack((model.free_time, density, inbound, falloff))
    peak = _Traffic(features.ctypes.data, *model.peak(probe), model.p.dir_weight)
    if np.array_equal(reference, _times(features, peak, slice(None))):
        return features
    return None


def _times(features, peak, edges):
    free, density, inbound, falloff = features[edges].T
    radial = peak.am * inbound - peak.pm * inbound
    factor = 1.0 + density * (peak.am + peak.pm + peak.direction * radial * falloff)
    return free * np.clip(factor, 0.8, 4.0)


def library_path():
    filename = {'win32': 'opennav_shortcuts.dll', 'darwin': 'libopennav_shortcuts.dylib'}.get(
        sys.platform, 'libopennav_shortcuts.so')
    return Path(__file__).resolve().parents[2] / 'native' / 'target' / 'release' / filename


def _library(path):
    lib = ct.PyDLL(str(path))
    lib.opennav_scratch_v1.argtypes = [ct.c_uint32]
    lib.opennav_scratch_v1.restype = ct.c_void_p
    lib.opennav_free_v1.argtypes = [ct.c_void_p]
    lib.opennav_free_v1.restype = None
    vector = np.ctypeslib.ndpointer
    indices = vector(np.uint32, ndim=1, flags=('C_CONTIGUOUS', 'ALIGNED'))
    lib.opennav_search_v2.argtypes = [
        ct.c_void_p, indices, indices, vector(np.float64, ndim=1, flags=('C_CONTIGUOUS', 'ALIGNED')),
        ct.c_size_t, ct.c_void_p, ct.POINTER(_Traffic), ct.POINTER(_Endpoint), ct.c_size_t,
        ct.POINTER(_Endpoint), ct.c_size_t,
        ct.POINTER(ct.c_uint32), ct.c_size_t, ct.POINTER(_Answer)]
    lib.opennav_search_v2.restype = ct.c_int32
    return lib


class MetroRouter(Router):
    """Same KD tree, point order and projection, without two lists of a million tiny arrays."""

    def _build_snap_index(self):
        graph = self.g
        self._k = (110540.0, 111320.0 * np.cos(np.radians(np.median(graph.node_lat))))
        counts = np.diff(graph.geom_off)
        sparse = np.flatnonzero(graph.length_m > 50 * (counts - 1))
        counts[sparse] = (graph.length_m[sparse] // 25).astype(np.int64) + 2
        offsets = np.r_[0, np.cumsum(counts)]
        self._snap_owner = np.repeat(np.arange(graph.n_edges, dtype=np.int32), counts)
        points = np.empty((len(self._snap_owner), 2))
        first = 0
        for edge in sparse:
            points[offsets[first]:offsets[edge]] = graph.geom[graph.geom_off[first]:graph.geom_off[edge]]
            geo = graph.edge_geom(edge)
            sample = np.linspace(0, 1, counts[edge])
            along = np.r_[0, np.cumsum(np.hypot(*np.diff(geo, axis=0).T))]
            along /= max(along[-1], 1e-12)
            for axis in (0, 1):
                points[offsets[edge]:offsets[edge + 1], axis] = np.interp(sample, along, geo[:, axis])
            first = edge + 1
        points[offsets[first]:] = graph.geom[graph.geom_off[first]:]
        points *= self._k
        from scipy.spatial import cKDTree  # scipy on first use: importing library_path stays light
        self._tree = cKDTree(points)


def _landmarks(router, offsets, targets):
    """Directed ALT: from and complemented to distances in eighths of seconds, saturated."""
    from scipy.sparse import csr_matrix
    from scipy.sparse.csgraph import connected_components, dijkstra
    graph = router.g
    count = graph.n_edges
    lower = router.turn_route + router.model.free_time[targets]
    np.maximum(lower, 1e-6, out=lower)
    forward = csr_matrix((lower, targets, offsets), shape=(count, count))
    _, components = connected_components(forward, connection='strong')
    candidates = np.flatnonzero(components == np.bincount(components).argmax())
    lat = graph.node_lat[graph.dst[candidates]]
    lon = graph.node_lon[graph.dst[candidates]]
    seeds = []
    for north in (0.05, 0.5, 0.95):
        for east in (0.05, 0.5, 0.95):
            if north != 0.5 or east != 0.5:
                delta = (lat - np.quantile(lat, north)) ** 2 + (lon - np.quantile(lon, east)) ** 2
                seeds.append(candidates[delta.argmin()])
    table = np.empty((count, 16), dtype=np.uint16)
    for direction, matrix in enumerate((forward, forward.T.tocsr())):
        for index, seed in enumerate(seeds):
            distance = dijkstra(matrix, indices=int(seed), limit=8192.0)
            lane = np.minimum(distance * 8, 65535).astype(np.uint16)
            table[:, 2 * index + direction] = ~lane if direction else lane
    return table


class NativeSearch:
    """One engine instance, immutable graph/model, reusable scratch; not for concurrent use."""

    def __init__(self, router, *, landmarks=True, library=None, lazy_traffic=False):
        self.router = router
        self.lib = _library(library or library_path())
        count = router.g.n_edges
        if not 0 < count <= 10_000_000 or len(router.t_in) >= 2**31:
            raise ValueError('native metro size limit exceeded')
        self.offsets = np.r_[0, np.bincount(router.t_in, minlength=count).cumsum()].astype(np.uint32)
        self.targets = router.t_out.astype(np.uint32)
        self.scratch = self.lib.opennav_scratch_v1(count)
        if not self.scratch:
            raise MemoryError('native scratch allocation failed')
        weakref.finalize(self, self.lib.opennav_free_v1, self.scratch)
        self.path = (ct.c_uint32 * 4096)()
        self.table = _landmarks(router, self.offsets, self.targets) if landmarks else None
        self._base_times = router.model.free_time
        self._base_turns = router.turn_route
        self._params = params_key(router.model.p)
        self._features = None
        self._peak = None
        if lazy_traffic and type(router.model) is CostModel:
            features = _features(router.model)
            if (features is not None and np.isfinite(features).all() and features[:, :2].min() >= 0
                    and np.abs(features[:, 2:]).max() <= 1 and abs(router.model.p.dir_weight) <= 1):
                self._features = features
        self._last_weights = None
        self._bounds = None
        self.fallbacks = self.expansions = self.reweights = 0
        self.snap_s = self.kernel_s = self.weights_s = self.fallback_s = 0.0

    def search(self, src, dst, when, traffic=True):
        router = self.router
        started = perf_counter()
        start = dict(src.edges)
        goal = dict(dst.edges)
        if not start or not goal or any(
                not 0 <= edge < router.g.n_edges or not 0 <= frac <= _MAX_SNAP_FRACTION
                for edge, frac in (*src.edges, *dst.edges)):
            raise ValueError('invalid native snap')
        self._peak = None
        if (self._features is not None and traffic and when is not None
                and router.turn_route is self._base_turns and router.model.free_time is self._base_times
                and params_key(router.model.p) == self._params):
            am, pm = router.model.peak(when)
            if min(am, pm) >= 0 and np.isfinite(am + pm):
                self._peak = _Traffic(self._features.ctypes.data, am, pm, router.model.p.dir_weight)
        if self._peak is not None:
            weights = router.turn_route
            endpoints = list(start.keys() | goal.keys())
            times = dict(zip(endpoints, _times(self._features, self._peak, endpoints)))
            bounds = self.table.ctypes.data if self.table is not None else None
        else:
            weights = router._weights(when, traffic)
            times = router.edge_time
            if weights is not self._last_weights:
                self.reweights += 1
                self._bounds = None
                if (self.table is not None and router.turn_route is self._base_turns
                        and np.all(times >= self._base_times)):
                    self._bounds = self.table.ctypes.data
                self._last_weights = weights
            bounds = self._bounds
        self.weights_s += perf_counter() - started
        offset = float(max(times[edge] for edge in goal)) + 1.0
        sources = (_Endpoint * len(start))(*[
            _Endpoint(edge, max((1 - frac) * times[edge], 1e-6), frac) for edge, frac in start.items()])
        goals = (_Endpoint * len(goal))(*[
            _Endpoint(edge, max(offset - (1 - frac) * times[edge], 1e-6), frac) for edge, frac in goal.items()])
        answer = _Answer()
        started = perf_counter()
        size = self.lib.opennav_search_v2(
            self.scratch, self.offsets, self.targets, weights, len(weights), bounds, self._peak,
            sources, len(start), goals, len(goal), self.path, len(self.path), ct.byref(answer))
        self.kernel_s += perf_counter() - started
        self.expansions += answer.expansions
        if size < 0:
            self._peak = None
            started = perf_counter()
            self.fallbacks += 1
            try:
                return router.search(src, dst, when, traffic=traffic, alternatives=0)[0]
            finally:
                self.fallback_s += perf_counter() - started
        if not size:
            raise ValueError('no route found between origin and destination')
        edges = self.path[:size]
        return RoutePath(edges, answer.cost - offset, start[edges[0]], goal[edges[-1]])

    def summary(self, origin, destination, departure):
        if not isinstance(departure, datetime) or departure.tzinfo is None or departure.utcoffset() is None:
            raise SummaryError(f'departure must be a datetime with an explicit UTC offset, got {departure!r}')
        origin = _point('origin', origin)
        destination = _point('destination', destination)
        try:
            started = perf_counter()
            src = self.router.snap(*origin)
            dst = self.router.snap(*destination)
            self.snap_s += perf_counter() - started
            path = self.search(src, dst, departure)
        except ValueError as exc:
            raise SummaryError(str(exc)) from None
        fractions = traversed_fractions(len(path.edges), path.start_frac, path.end_frac)
        if self._peak is None:
            times, turns = self.router.path_times(path)
        else:
            edges = np.asarray(path.edges)
            times = _times(self._features, self._peak, edges) * fractions
            turns = np.zeros(len(edges))
            if len(edges) > 1:
                turns[1:] = self.router.model.turn_costs(edges[:-1], edges[1:], routing=False)
        lengths = self.router.g.length_m[path.edges] * fractions
        return float(lengths.sum()), float((times + turns).sum())


def load_region(region):
    from ..data.regions import region_dir
    path = region_dir(region) / 'graph.pkl'
    if not path.is_file():
        raise ValueError(f'region {region!r} is not prebuilt')
    return MetroRouter(RoadGraph.load(path))


def main():
    from ..batch import run_batch_files
    from ..data.regions import region_for

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input')
    parser.add_argument('output')
    parser.add_argument('--region', default='atlanta')
    parser.add_argument('--no-landmarks', action='store_true')
    parser.add_argument('--eager-traffic', action='store_true')
    args = parser.parse_args()
    try:
        engine = NativeSearch(load_region(args.region), landmarks=not args.no_landmarks,
                              lazy_traffic=not args.eager_traffic)

        def select(points):
            if region_for(points) != args.region:
                raise ValueError(f'trip outside loaded region {args.region!r}')
            return engine

        stats = run_batch_files(args.input, args.output, NativeSearch.summary, select)
    except (OSError, ValueError, AttributeError) as exc:
        parser.error(str(exc))
    print(f'routed={stats.routed} failed={stats.failed} fallbacks={engine.fallbacks}', file=sys.stderr)


if __name__ == '__main__':
    main()


def __getattr__(name):
    # `region_dir` / `region_for` used to be imported here at module level (benchmarks import them from this
    # module); they load on first access so `library_path` stays importable without the provider stack.
    if name in ('region_dir', 'region_for'):
        from ..data import regions
        return getattr(regions, name)
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
