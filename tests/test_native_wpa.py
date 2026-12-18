"""WP-A (#52 review 2): lazy route edges (`EdgeList`), `NoRouteError`, the scratch ledger line tracking current
search state, the bound graph charged at its in-memory size, and the optional glibc allocator trim."""
import pickle
import random
from datetime import timedelta

import numpy as np
import pytest

from opennav.measure.ledger import AllocatorTrim, Ledger, deep_sizeof, register_router
from opennav.tiles import EdgeList, NoRouteError, SnapError
from opennav.tiles.native import NativeTileRouter
from opennav.tiles.router import EdgeRef
from test_native_wp1 import island_point, islands, main_point, native_library  # noqa: F401 (fixtures)
from test_tiles import WHEN


def test_edge_list_is_the_list_of_its_edge_refs():
    refs = [EdgeRef(3, 7, 2**63 + 5), EdgeRef(3, 8, 11), EdgeRef(4, 0, 2**64 - 1)]
    edges = EdgeList([r.tile for r in refs], [r.local for r in refs], np.array([r.key for r in refs], np.uint64))
    assert len(edges) == 3 and list(edges) == refs and edges == refs and refs == edges
    assert (edges, 1.0) == (refs, 1.0)  # as in tests comparing (route.edges, cost) tuples
    assert edges[0] == refs[0] and edges[-1] == refs[-1] and type(edges[1].key) is int
    assert edges[1:] == refs[1:] and isinstance(edges[1:], EdgeList)
    assert list(reversed(edges)) == refs[::-1]
    assert edges.keys() == [r.key for r in refs]
    assert pickle.loads(pickle.dumps(edges)) == edges
    assert edges != refs[:2] and edges != EdgeList([3], [7], [1])
    with pytest.raises(IndexError):
        edges[3]
    with pytest.raises(TypeError):
        hash(edges)
    # a key column of another integer type converts exactly (or fails), never through float
    assert EdgeList([1], [2], np.array([2**62 + 1], np.int64)).keys() == [2**62 + 1]
    with pytest.raises(OverflowError):
        EdgeList([1], [2], np.array([-1], np.int64))
    with pytest.raises(ValueError):
        EdgeList([1, 2], [2], [3])


def test_no_route_error_is_a_snap_error():
    assert issubclass(NoRouteError, SnapError)


def test_native_routes_have_lazy_edges_and_unreachable_trips_raise_no_route(islands):  # noqa: F811
    store, params = islands['store'], islands['params']
    router = NativeTileRouter(store, params, pages=islands['without'], cache_bytes=300_000)
    rng = random.Random(5)
    route = router.route(main_point(rng), main_point(rng), WHEN)
    assert isinstance(route.edges, EdgeList) and len(route.edges) > 1
    refs = list(route.edges)
    assert all(isinstance(r, EdgeRef) for r in refs) and route.edges == refs
    for r in refs:  # each edge's key is the package's key for (tile, local)
        assert int(store.load(r.tile).c['edge_key'][r.local]) == r.key
    with pytest.raises(NoRouteError, match='no route found'):
        router.route(main_point(rng), island_point(rng), WHEN)
    pruned = NativeTileRouter(store, params, pages=islands['with_components'], cache_bytes=300_000)
    with pytest.raises(NoRouteError, match='no route found'):
        pruned.route(main_point(rng), island_point(rng), WHEN)


def test_scratch_ledger_line_is_current_and_the_ledger_keeps_the_peak(islands):  # noqa: F811
    store, params = islands['store'], islands['params']
    ledger = Ledger()
    router = NativeTileRouter(store, params, pages=islands['without'], cache_bytes=300_000, ledger=ledger)
    key = ('scratch', (id(router), 'native'))
    rng = random.Random(11)
    values = []
    for index in range(40):
        try:
            router.route(main_point(rng), main_point(rng), WHEN + timedelta(minutes=31 * index))
        except SnapError:
            continue
        values.append((router.last_scratch_bytes, ledger._entries.get(key, 0)))
    assert values and all(line == now for now, line in values)  # the line is the current value
    assert len({now for now, _ in values}) > 1  # it moves both ways, not a high-water latch
    assert router.peak_scratch_bytes == max(now for now, _ in values)
    assert ledger.report()['lines']['scratch']['peak'] >= router.peak_scratch_bytes


def test_bound_graph_is_charged_at_its_memory_size(islands):  # noqa: F811
    store, params = islands['store'], islands['params']
    cache = 3_000_000
    router = NativeTileRouter(store, params, pages=islands['without'], cache_bytes=cache)
    prepared = router.prepared
    assert prepared.bound_memory_bytes > 0
    raw = min(cache // 4, max(tile['bytes'] for tile in store.tiles) * 3)
    own = cache - raw if router.snap_pages is None else cache - router.snap_pages.budget
    assert router.page_budget == own - prepared.bound_memory_bytes


def test_ledger_counts_v2_snap_entries(islands):  # noqa: F811
    store, params = islands['store'], islands['params']
    router = NativeTileRouter(store, params, pages=islands['without'], cache_bytes=300_000)
    parts = register_router(None, router)
    prepared = router.prepared
    seen: set = set()
    want = sum(deep_sizeof(getattr(prepared, k, None), seen)
               for k in ('pages', 'snap_entries', 'snap_entries_v2', 'transit_entries'))
    assert parts['native_index'] == want


def test_allocator_trim_settings_and_counting():
    assert not AllocatorTrim('').enabled and not AllocatorTrim('0').enabled and not AllocatorTrim('off').enabled
    steady = AllocatorTrim('steady')
    assert steady.enabled and steady.every == 0
    with pytest.raises(ValueError):
        AllocatorTrim('-1')
    trim = AllocatorTrim('3')
    calls = []
    trim._fn = lambda pad: calls.append(pad) or 1
    for _ in range(7):
        trim.note_trip()
    assert calls == [0, 0] and trim.calls == 2 and trim.released == 2
    trim.before_steady()
    assert trim.calls == 3 and trim.stats()['every_trips'] == 3
    off = AllocatorTrim('off')
    off.note_trip()
    off.before_steady()
    assert off.calls == 0 and off.stats()['setting'] == 'off'
