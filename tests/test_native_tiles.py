"""Offline exactness, paging and errors for the optional tiled cdylib."""
import ctypes as ct
from datetime import timedelta
import os
import random

import numpy as np
import pytest

from opennav.engine.graph import build_graph
from opennav.engine.profile import CostModel, Params
from opennav.engine.search import Router
from opennav.tiles import (SearchLimitError, SnapError, TileIntegrityError, TileMismatchError, TileRouter, TileStore,
                           build_tiles)
from opennav.tiles.native import NativeTileRouter, tile_library_path
from opennav.tiles.native_pages import prepare_pages
from opennav.tiles.snap import write_snap_order
from test_engine import ONE_WAY, S, _graph, seg
from test_tile_snap import package, points, same_snap, twin_rows
from test_tiles import ROUTES, WHEN, assert_same, fx, grid_rows, near, oracle_route, write_parquet


@pytest.fixture(scope='module', autouse=True)
def native_library():
    path = tile_library_path()
    if not os.environ.get('OPENNAV_TILE_LIBRARY') and (
            not path.is_file() or not hasattr(ct.PyDLL(str(path)), 'opennav_tiles_begin_v1')):
        pytest.skip('build native tiled release library first (native/tiles.md)')


@pytest.mark.parametrize('budget', [0, 100_000])
@pytest.mark.parametrize('prepared', [False, True])
def test_directed_boundary_turns_and_traffic(fx, budget, prepared, tmp_path):
    pages = tmp_path / 'pages' if prepared else None
    if prepared:
        prepare_pages(fx['store'], pages, fx['params'])
    router = NativeTileRouter(fx['store'], fx['params'], cache_bytes=budget, pages=pages)
    for when in (None, WHEN, WHEN + timedelta(days=4, hours=9)):
        for origin, destination in ROUTES:
            assert_same(fx, router, near(origin), near(destination), when, when is not None)
        assert_same(fx, router, (33.005, -0.007), near('D'), when, when is not None)
    bounds = router.prepared.bound_bytes if prepared else 0
    assert router.cache.bytes + router.peak_page_bytes + bounds <= budget
    if prepared:
        assert bool(bounds) == bool(budget)
    if not budget:
        assert router.cache.stats['misses'] == router.cache.stats['evictions']


@pytest.mark.parametrize('budget', [0, 40_000])
def test_one_way_partial_trip_and_return_to_start(tmp_path, budget):
    graph = _graph(tmp_path, [
        seg('PQ', [(0, 0), (S, 0)], [('P', 0), ('Q', 1)], cls='primary', access=ONE_WAY),
        seg('QR', [(S, 0), (S / 2, S)], [('Q', 0), ('R', 1)], access=ONE_WAY),
        seg('RP', [(S / 2, S), (0, 0)], [('R', 0), ('P', 1)], access=ONE_WAY),
    ])
    root = tmp_path / 'pkg'
    build_tiles(graph, root, tile_target_edges=1, params=Params())
    pages = tmp_path / 'pages'
    prepare_pages(TileStore(root), pages, Params())
    router = NativeTileRouter(TileStore(root), Params(), cache_bytes=budget, pages=pages)
    fixture = dict(g=graph, oracle=Router(graph, CostModel(graph, Params())))
    origin, destination = (0, 0.8 * S), (0, 0.3 * S)
    route = assert_same(fixture, router, origin, destination)
    assert len(route.edges) == 4 and route.edges[0] == route.edges[-1]
    assert route.tiles_touched >= 2
    assert len(assert_same(fixture, router, destination, origin).edges) == 1
    assert_same(fixture, router, origin, origin)


def test_unreachable_and_sink_edge(tmp_path):
    graph = _graph(tmp_path, [seg('PQ', [(0, 0), (S, 0)], [('P', 0), ('Q', 1)], cls='primary', access=ONE_WAY)])
    root = tmp_path / 'pkg'
    build_tiles(graph, root, tile_target_edges=1, params=Params())
    router = NativeTileRouter(TileStore(root), Params())
    origin, destination = (0, 0.8 * S), (0, 0.3 * S)
    with pytest.raises(SnapError, match='no route'):
        router.route(origin, destination, WHEN)
    route = router.route(destination, origin, WHEN)
    assert route.distance_m == pytest.approx(graph.length_m[0] * 0.5)
    assert not router.last_sweeps


def test_state_limit_and_integrity_fail_closed(fx, monkeypatch):
    store = fx['store']
    router = NativeTileRouter(store, fx['params'], max_states=2, cache_bytes=0)
    source, target = router.snap(*near('A')), router.snap(*near('H'))
    with pytest.raises(SearchLimitError):
        router.search(source, target, WHEN)
    router = NativeTileRouter(store, fx['params'], cache_bytes=0)
    original = store.load

    def malformed(owner):
        tile = original(owner)
        tile.c['dst_slot'] = tile.c['dst_slot'].astype(np.int64)
        return tile

    with monkeypatch.context() as context:
        context.setattr(store, 'load', malformed)
        with pytest.raises(TileIntegrityError, match='invalid tile column'):
            router.search(source, target, WHEN)
    assert router.search(source, target, WHEN).tiles_touched == 2


@pytest.mark.parametrize('evict', [False, True])
def test_prepared_reuse_across_minutes_and_eviction(fx, tmp_path, evict):
    pages = tmp_path / 'pages'
    store, params = fx['store'], fx['params']
    prepare_pages(store, pages, params, fine_bounds=True)
    router = NativeTileRouter(store, params, pages=pages, cache_bytes=100_000)
    if evict:
        largest = max(size for _, size, _ in router.prepared.pages)
        budget = (largest + router.prepared.bound_bytes + router.prepared.landmark_bytes) * 4 // 3 + 1
        router = NativeTileRouter(store, params, pages=pages, cache_bytes=budget)
    prepared = router.prepared
    assert prepared.bound_bytes
    costs = []
    for when in (WHEN, WHEN + timedelta(minutes=1), WHEN + timedelta(hours=9), None, WHEN):
        route = assert_same(fx, router, near('A'), near('H'), when, when is not None)
        costs.append(route.cost)
        assert prepared.resident == sum(prepared.pages[owner][1] for owner in prepared.decoded)
        assert router.peak_page_bytes <= router.page_budget
    assert costs[0] == costs[-1] and costs[0] != costs[1]
    if evict:
        assert prepared.evictions and prepared.reads > store.n_tiles
    else:
        assert prepared.reads == store.n_tiles and prepared.hits >= 4 * store.n_tiles
        assert all(not array.flags.writeable for page in prepared.decoded.values() for array in page.values())


def test_native_pages_fail_closed(fx, tmp_path):
    store, params = fx['store'], fx['params']
    pages = tmp_path / 'pages'
    prepare_pages(store, pages, params)
    with pytest.raises(TileMismatchError):
        NativeTileRouter(store, Params(uturn_s=88), pages=pages)
    router = NativeTileRouter(store, params, pages=pages)
    source, target = router.snap(*near('A')), router.snap(*near('H'))
    with (pages / 'pages.bin').open('r+b') as stream:
        stream.seek(router.prepared.pages[source.edges[0][0].tile][0])
        stream.write(b'!')
    with pytest.raises(TileIntegrityError, match='SHA-256'):
        router.search(source, target, WHEN)
    with (pages / 'bounds.bin').open('r+b') as stream:
        stream.write(b'!')
    with pytest.raises(TileIntegrityError, match='bounds'):
        NativeTileRouter(store, params, pages=pages)


def test_spatial_blocks_eviction_and_order(tmp_path):
    graph, root = package(tmp_path, grid_rows(random.Random(11), nx=13, ny=10)[0], target=300)
    store = TileStore(root)
    pages = tmp_path / 'pages'
    prepare_pages(store, pages, Params(), snap_index=True)
    write_snap_order(graph, root)
    oracle = Router(graph, CostModel(graph, Params()))
    raw = TileRouter(store, Params(), snap_order=True)
    routers = [NativeTileRouter(store, Params(), pages=pages, cache_bytes=budget, snap_order=True)
               for budget in (0, 60_000, 4_000_000)]
    for point in points(random.Random(1), graph, 60):
        expected = raw.snap(*point)
        if not expected.tie:
            same_snap(graph, oracle.snap(*point), expected)
        for router in routers:
            assert router.snap(*point) == expected
            blocks = router.snap_pages
            assert blocks.native and blocks.resident <= blocks.budget
            assert not router.cache.stats['misses']
    assert not routers[0].snap_pages.cached and not routers[0].snap_pages.resident
    assert routers[1].snap_pages.evictions
    assert routers[2].snap_pages.hits and routers[2].snap_pages.reads < routers[1].snap_pages.reads


def test_spatial_blocks_keep_highways_in_nearest_64(tmp_path):
    rows = [seg('MW', [(0.0, 33.0), (0.09, 33.0)], [('m0', 0), ('m1', 1)], cls='motorway'),
            seg('RES', [(0.0, 33.012), (0.09, 33.012)], [('r0', 0), ('r1', 1)])]
    graph, root = package(tmp_path, rows, target=1)
    write_snap_order(graph, root)
    store, pages = TileStore(root), tmp_path / 'pages'
    prepare_pages(store, pages, Params(), snap_index=True)
    router = NativeTileRouter(store, Params(), pages=pages, cache_bytes=0)
    point = 33.0003, 0.045
    with pytest.raises(SnapError):
        router.snap(*point)
    same_snap(graph, Router(graph, CostModel(graph, Params())).snap(*point, allow_highway=True),
              router.snap(*point, allow_highway=True))


def test_spatial_blocks_do_not_drop_equal_cutoff_owners(tmp_path):
    rows = [seg(f'road{number}', [(0., 33.), (0.004, 33.)], [(f'a{number}', 0), (f'b{number}', 1)],
                cls='primary') for number in range(90)]
    graph, root = package(tmp_path, rows, target=1000)
    store, pages = TileStore(root), tmp_path / 'pages'
    write_snap_order(graph, root)
    prepare_pages(store, pages, Params(), snap_index=True)
    point = 33., 0.
    raw = TileRouter(store, Params()).snap(*point)
    indexed = NativeTileRouter(store, Params(), pages=pages, cache_bytes=0)
    assert graph.n_edges > 128
    assert indexed.snap(*point) == raw
    assert indexed.snap_pages.reads >= 3


def test_spatial_blocks_check_integrity_and_order(tmp_path):
    graph, root = package(tmp_path, twin_rows('TB', 'TA'), target=1000)
    store, pages = TileStore(root), tmp_path / 'pages'
    prepare_pages(store, pages, Params(), snap_index=True)
    point = 33.0002, 0.002
    assert NativeTileRouter(store, Params(), pages=pages).snap(*point).tie
    write_snap_order(graph, root)
    router = NativeTileRouter(store, Params(), pages=pages, cache_bytes=0)
    same_snap(graph, Router(graph, CostModel(graph, Params())).snap(*point), router.snap(*point))
    path = pages / 'snap.bin'
    original = path.read_bytes()
    for offset in (0, router.snap_pages.entries[0][0]):
        with path.open('r+b') as stream:
            stream.seek(offset)
            stream.write(b'!')
        with pytest.raises(TileIntegrityError, match='SHA-256'):
            router.snap(*point)
        path.write_bytes(original)
    path.write_bytes(original[:-1])
    with pytest.raises(TileIntegrityError, match='size'):
        NativeTileRouter(store, Params(), pages=pages)


@pytest.mark.parametrize('direction', [0.6, 4.0])
def test_small_cache_reopens_cheaper_arrivals_and_reduces_reads(tmp_path, direction):
    rng = random.Random(11)
    rows, _ = grid_rows(rng)
    graph = build_graph(write_parquet(rows, tmp_path / 'grid.parquet'))
    params = Params(dir_weight=direction)
    fixture = dict(g=graph, oracle=Router(graph, CostModel(graph, params)))
    root = tmp_path / 'pkg'
    build_tiles(graph, root, params=params, tile_target_edges=25)
    store = TileStore(root)
    router = NativeTileRouter(store, params, cache_bytes=0)
    cached = NativeTileRouter(store, params, cache_bytes=40_000)
    pages = tmp_path / 'pages'
    prepare_pages(store, pages, params)
    accelerated = NativeTileRouter(store, params, pages=pages, cache_bytes=40_000)
    assert accelerated.prepared.bound_bytes > 0
    reopened = compared = 0

    def point():
        return 33 + rng.uniform(0, 0.024), -0.018 + rng.uniform(0, 0.032)

    for index in range(32):
        origin, destination = point(), point()
        when = WHEN + timedelta(hours=index * 3)
        source, target = cached.snap(*origin), cached.snap(*destination)
        if source.tie or target.tie:
            continue
        try:
            want = oracle_route(fixture, origin, destination, when)
        except ValueError:
            with pytest.raises(SnapError):
                router.search(source, target, when)
            with pytest.raises(SnapError):
                accelerated.search(source, target, when)
            continue
        baseline = router.cache.stats['bytes_read']
        actual = router.search(source, target, when)
        assert actual == cached.search(source, target, when)
        fast = accelerated.search(source, target, when)
        assert fast.edges == actual.edges
        assert fast.cost == pytest.approx(actual.cost, rel=1e-12)
        assert fast.duration_s == pytest.approx(actual.duration_s, rel=1e-12)
        assert fast.distance_m == actual.distance_m
        assert actual.cost == pytest.approx(want['cost'], rel=1e-9, abs=1e-6)
        assert actual.distance_m == pytest.approx(want['dist'], rel=1e-9)
        assert actual.duration_s == pytest.approx(want['dur'], rel=1e-9)
        assert [ref.key for ref in actual.edges] == want['keys']
        compared += 1
        reopened += router.last_expansions > actual.states
        if compared == 1:
            reference = TileRouter(store, params, cache_bytes=0)
            reference.search(source, target, when)
            assert router.cache.stats['bytes_read'] - baseline < reference.cache.stats['bytes_read']
    assert compared >= 15 and reopened
    assert cached.cache.bytes + cached.peak_page_bytes <= 40_000
    assert cached.page_misses < router.page_misses
    assert not accelerated.cache.stats['misses']
    assert accelerated.peak_page_bytes + accelerated.prepared.bound_bytes + accelerated.cache.max_bytes <= 40_000


@pytest.mark.parametrize('direction', [0.6, 4.0])
def test_transit_core_exact_mixed_minutes_eviction_and_zero_cache(tmp_path, direction):
    rng = random.Random(17)
    rows, _ = grid_rows(rng, nx=10, ny=8)
    graph = build_graph(write_parquet(rows, tmp_path / 'grid.parquet'))
    params = Params(dir_weight=direction)
    fixture = dict(g=graph, oracle=Router(graph, CostModel(graph, params)))
    root = tmp_path / 'pkg'
    build_tiles(graph, root, params=params, tile_target_edges=25)
    store = TileStore(root)
    write_snap_order(graph, root)
    pages = tmp_path / 'pages-transit'
    stats = prepare_pages(store, pages, params, fine_bounds=True, snap_index=True, transit_core=True)
    if direction == 0.6:
        assert stats['transit_tiles'] == store.n_tiles
    plain_pages = tmp_path / 'pages-plain'
    prepare_pages(store, plain_pages, params, fine_bounds=True, snap_index=True, transit_core=False)

    zero = NativeTileRouter(store, params, pages=pages, cache_bytes=0)
    tight_budget = 64_000
    tight = NativeTileRouter(store, params, pages=pages, cache_bytes=tight_budget)
    warm = NativeTileRouter(store, params, pages=pages, cache_bytes=4_000_000)
    plain = NativeTileRouter(store, params, pages=plain_pages, cache_bytes=4_000_000)

    def point():
        return 33 + rng.uniform(0, 0.036), -0.018 + rng.uniform(0, 0.044)

    compared = 0
    for index in range(36):
        origin, destination = point(), point()
        traffic = index % 5 != 0
        when = None if not traffic else WHEN + timedelta(minutes=index * 37)
        source, target = warm.snap(*origin), warm.snap(*destination)
        if source.tie or target.tie:
            continue
        try:
            want = oracle_route(fixture, origin, destination, when, traffic)
        except ValueError:
            for r in (zero, tight, warm):
                with pytest.raises(SnapError):
                    r.search(source, target, when, traffic=traffic)
            continue
        expected = plain.search(source, target, when, traffic=traffic)
        for r in (zero, tight, warm):
            actual = r.search(source, target, when, traffic=traffic)
            assert actual.edges == expected.edges
            assert [ref.key for ref in actual.edges] == want['keys']
            assert actual.cost == pytest.approx(want['cost'], rel=1e-9, abs=1e-6)
            assert actual.distance_m == pytest.approx(want['dist'], rel=1e-9, abs=1e-6)
            assert actual.duration_s == pytest.approx(want['dur'], rel=1e-9, abs=1e-6)
        compared += 1

    assert compared >= 15
    assert zero.peak_page_bytes == 0
    assert zero.prepared.total_resident == 0
    assert tight.peak_page_bytes <= tight.page_budget
    assert tight.prepared.evictions + tight.prepared.transit_evictions > 0
    if direction == 0.6:
        assert warm.prepared.transit_reads > 0
        assert warm.prepared.transit_hits > 0
        assert warm.page_misses < plain.page_misses


def test_transit_core_one_way_return_loop_and_integrity_fail_closed(tmp_path):
    graph = _graph(tmp_path, [
        seg('PQ', [(0, 0), (S, 0)], [('P', 0), ('Q', 1)], cls='primary', access=ONE_WAY),
        seg('QR', [(S, 0), (S / 2, S)], [('Q', 0), ('R', 1)], access=ONE_WAY),
        seg('RP', [(S / 2, S), (0, 0)], [('R', 0), ('P', 1)], access=ONE_WAY),
    ])
    root = tmp_path / 'pkg'
    build_tiles(graph, root, tile_target_edges=1, params=Params())
    store = TileStore(root)
    pages = tmp_path / 'pages'
    prepare_pages(store, pages, Params(), transit_core=True)
    fixture = dict(g=graph, oracle=Router(graph, CostModel(graph, Params())))
    origin, destination = (0, 0.8 * S), (0, 0.3 * S)
    for budget in (0, 40_000):
        router = NativeTileRouter(store, Params(), cache_bytes=budget, pages=pages)
        route = assert_same(fixture, router, origin, destination)
        assert len(route.edges) == 4 and route.edges[0] == route.edges[-1]
        assert len(assert_same(fixture, router, destination, origin).edges) == 1
        assert assert_same(fixture, router, origin, origin).distance_m == pytest.approx(0.0)

    # Tamper tests on transit.bin (core chunk, unpack chunk, and file truncation)
    router = NativeTileRouter(store, Params(), cache_bytes=0, pages=pages)
    src, dst = router.snap(*origin), router.snap(*destination)
    path = pages / 'transit.bin'
    original = path.read_bytes()
    # Find the intermediate tile used by the loop (not the start/target tile)
    start_tile = src.edges[0][0].tile
    mid_tile = next(t for t, entry in enumerate(router.prepared.transit_entries)
                    if t != start_tile and entry is not None)
    for chunk_idx in (0, 1):
        offset = router.prepared.transit_entries[mid_tile][chunk_idx][0]
        with path.open('r+b') as stream:
            stream.seek(offset)
            stream.write(b'!')
        with pytest.raises(TileIntegrityError, match='SHA-256'):
            router.search(src, dst, WHEN)
        path.write_bytes(original)
    path.write_bytes(original[:-1])
    with pytest.raises(TileIntegrityError, match='size'):
        NativeTileRouter(store, Params(), pages=pages)


def test_coarse_bounds_limits_and_rebuild_keep_routes_exact(tmp_path):
    """Multi-state packages need a coarser bound graph (bounds_cell_deg) and higher limits. Coarser cells only
    loosen the lower bound: routes stay identical to the oracle, with the bounds rebuilt in place too."""
    from opennav.tiles.native_pages import prepare_bounds

    rng = random.Random(23)
    rows, _ = grid_rows(rng, nx=10, ny=8)
    graph = build_graph(write_parquet(rows, tmp_path / 'grid.parquet'))
    params = Params()
    fixture = dict(g=graph, oracle=Router(graph, CostModel(graph, params)))
    root = tmp_path / 'pkg'
    build_tiles(graph, root, params=params, tile_target_edges=25)
    store = TileStore(root)
    pages = tmp_path / 'pages'
    skipped = prepare_pages(store, pages, params, transit_core=True, bounds_limits=dict(max_groups=1))
    assert 'max_groups' in skipped['bounds_skipped'] and not (pages / 'bounds.bin').exists()
    stats = prepare_bounds(store, pages, params, cell_deg=0.02)
    assert stats['bound_groups'] >= 1 and (pages / 'bounds.bin').exists()
    coarse = NativeTileRouter(store, params, pages=pages, cache_bytes=4_000_000)
    assert coarse.prepared.bound_bytes
    fine_pages = tmp_path / 'pages-fine'
    fine_stats = prepare_pages(store, fine_pages, params, fine_bounds=True, transit_core=True)
    assert fine_stats['bound_groups'] > stats['bound_groups']
    fine = NativeTileRouter(store, params, pages=fine_pages, cache_bytes=4_000_000)
    compared = 0
    for index in range(30):
        origin = 33 + rng.uniform(0, 0.036), -0.018 + rng.uniform(0, 0.044)
        destination = 33 + rng.uniform(0, 0.036), -0.018 + rng.uniform(0, 0.044)
        when = WHEN + timedelta(minutes=index * 41)
        source, target = fine.snap(*origin), fine.snap(*destination)
        if source.tie or target.tie:
            continue
        try:
            want = oracle_route(fixture, origin, destination, when, True)
        except ValueError:
            continue
        for router in (coarse, fine):
            actual = router.search(source, target, when)
            assert [ref.key for ref in actual.edges] == want['keys']
            assert actual.duration_s == pytest.approx(want['dur'], rel=1e-9, abs=1e-6)
        compared += 1
    assert compared >= 10


def test_parallel_preparation_is_byte_identical(tmp_path):
    """workers > 1 writes pages, snap blocks, bounds and transit cores in tile order: same bytes as one process."""
    from opennav.tiles.native_pages import prepare_bounds

    rows, _ = grid_rows(random.Random(5), nx=10, ny=8)
    graph = build_graph(write_parquet(rows, tmp_path / 'grid.parquet'))
    params = Params()
    root = tmp_path / 'pkg'
    build_tiles(graph, root, params=params, tile_target_edges=25)
    store = TileStore(root)
    one, two = tmp_path / 'one', tmp_path / 'two'
    stats = [prepare_pages(store, d, params, fine_bounds=True, snap_index=True, transit_core=True, workers=w)
             for d, w in ((one, 1), (two, 2))]
    assert stats[0] == stats[1] and stats[0]['bound_groups'] and stats[0]['transit_tiles']
    names = sorted(f.name for f in one.iterdir())
    assert names == sorted(f.name for f in two.iterdir())
    assert all((one / n).read_bytes() == (two / n).read_bytes() for n in names)
    assert prepare_bounds(store, one, params, cell_deg=0.02) == prepare_bounds(store, two, params, cell_deg=0.02,
                                                                                workers=2)
    assert all((one / n).read_bytes() == (two / n).read_bytes() for n in names)


def test_full_page_read_once_per_query_when_transit_lru_fills_budget(tmp_path):
    """Admitting a page's weights must not evict the page itself: with the transit LRU filling the budget, that made
    the page unretainable and every later lookup in the same query re-read it (found on the multi-state package:
    up to 114 reads of one page per query). Without the fix, 5 of these 40 queries re-read a page."""
    rows, _ = grid_rows(random.Random(29), nx=10, ny=8)
    graph = build_graph(write_parquet(rows, tmp_path / 'grid.parquet'))
    params = Params()
    root = tmp_path / 'pkg'
    build_tiles(graph, root, params=params, tile_target_edges=25)
    store = TileStore(root)
    pages = tmp_path / 'pages'
    prepare_pages(store, pages, params, transit_core=True)
    router = NativeTileRouter(store, params, pages=pages, cache_bytes=60_000)
    prepared = router.prepared
    load = prepared.load
    reads = []

    def counting(stream, owner, available, pinned=()):
        if owner not in prepared.decoded:
            reads.append(owner)
        return load(stream, owner, available, pinned)

    prepared.load = counting
    rng = random.Random(3)
    routed = 0
    for index in range(40):
        origin = 33 + rng.uniform(0, 0.036), -0.018 + rng.uniform(0, 0.044)
        destination = 33 + rng.uniform(0, 0.036), -0.018 + rng.uniform(0, 0.044)
        source, target = router.snap(*origin), router.snap(*destination)
        reads.clear()
        try:
            router.search(source, target, WHEN + timedelta(minutes=index))
        except SnapError:
            continue
        assert len(reads) == len(set(reads)), reads
        routed += 1
    assert routed >= 30 and prepared.transit_evictions
