"""One page cache shared by thread routers (WP2.2): `thread_router(shared_cache=True)` routes with the owner's
`PageCache` (one LRU, one budget, thread-safe). Routes stay identical, bit for bit, to one router in one thread,
under concurrent eviction; the budget is respected; cores another thread evicts never leave a core table while a
native call reads it. Also the eviction orders, thread-safe file counters and the workload's thread mode."""
import ctypes as ct
import gc
import os
import random
import threading
import time
from datetime import timedelta

import pytest

from opennav.engine.graph import build_graph
from opennav.engine.profile import Params
from opennav.tiles import TileStore, build_tiles
from opennav.tiles.compact import convert_sidecar
from opennav.tiles.native import NativeTileRouter, tile_library_path
from opennav.tiles.native_pages import EVICTION_POLICIES, PageCache, prepare_pages
from opennav.tiles.snap import write_snap_order
from test_native_wp1 import outcome
from test_tiles import WHEN, grid_rows, write_parquet


@pytest.fixture(scope='module', autouse=True)
def native_library():
    path = tile_library_path()
    if not os.environ.get('OPENNAV_TILE_LIBRARY') and (
            not path.is_file() or not hasattr(ct.PyDLL(str(path)), 'opennav_tiles_unpack_blocks_v1')):
        pytest.skip('build native tiled release library first (native/tiles.md)')


@pytest.fixture(scope='module')
def grid(tmp_path_factory):
    tmp = tmp_path_factory.mktemp('shared')
    rows, _ = grid_rows(random.Random(23), nx=12, ny=10)
    for row in rows:  # some tiles without traffic: compact static pages and cores
        if int(row['id'].rsplit('_', 1)[1]) >= 6:
            row['class'] = 'residential'
    graph = build_graph(write_parquet(rows, tmp / 'grid.parquet'))
    params = Params(dir_weight=0.6, urban_radius_m=150.0)
    root = tmp / 'pkg'
    build_tiles(graph, root, params=params, tile_target_edges=25)
    write_snap_order(graph, root)
    store = TileStore(root)
    v1 = tmp / 'v1'
    prepare_pages(store, v1, params, fine_bounds=True, snap_index=True, transit_core=True)
    v2 = tmp / 'v2'
    convert_sidecar(store, v1, v2, params, block_bytes=400)
    return dict(store=store, params=params, v1=v1, v2=v2)


def work(n, seed=5):
    rng = random.Random(seed)

    def point():
        return 33 + rng.uniform(0, 0.036), -0.018 + rng.uniform(0, 0.044)
    return [(point(), point(), WHEN + timedelta(minutes=41 * k)) for k in range(n)]


def run_threads(routers, items, repeat=2):
    """Each router in its own thread routes every item `repeat` times (all threads start together)."""
    results, errors = [None] * len(routers), []
    barrier = threading.Barrier(len(routers))

    def body(i):
        try:
            barrier.wait()
            results[i] = [[outcome(routers[i], o, d, w) for o, d, w in items] for _ in range(repeat)]
        except BaseException as error:  # noqa: BLE001 (reported below)
            errors.append(error)
    threads = [threading.Thread(target=body, args=(i,)) for i in range(len(routers))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors
    return results


@pytest.mark.parametrize('sidecar', ['v1', 'v2'])
@pytest.mark.parametrize('budget', [4_000_000, 160_000])   # roomy, and evicting all the time
def test_shared_cache_threads_match_one_router_bit_for_bit(grid, sidecar, budget):
    store, params, pages = grid['store'], grid['params'], grid[sidecar]
    items = work(30)
    reference = NativeTileRouter(store, params, pages=pages, cache_bytes=4_000_000)
    want = [outcome(reference, o, d, w) for o, d, w in items]
    assert sum(isinstance(x[0], float) for x in want) >= 15
    owner = NativeTileRouter(store, params, pages=pages, cache_bytes=budget)
    before = owner.page_budget
    routers = [owner] + [owner.thread_router(shared_cache=True) for _ in range(3)]
    for r in routers[1:]:
        assert r.prepared.cache is owner.prepared.cache and r.prepared is not owner.prepared
        assert r.shares_cache and r.page_budget == owner.page_budget
    # one snap LRU (snap.bin v2) for all of them: the owner's, already outside the page budget (review 2 WP-C)
    assert all(r.snap_pages.native and r.snap_pages.owner is owner.snap_pages for r in routers)
    assert all(r._own_bytes == 0 for r in routers[1:]) and owner.page_budget == before
    for got in run_threads(routers, items):
        assert all(run == want for run in got)
    cache = owner.prepared.cache
    evicted = sum(r.prepared.evictions + r.prepared.transit_evictions for r in routers)
    assert (evicted > 0) == (budget < 1_000_000), evicted
    assert cache.total <= owner.page_budget and not cache.queries   # no query left registered (or pinned)
    assert max(r.peak_page_bytes for r in routers) <= owner.page_budget
    # every core a table points at is held by that router and is the cached copy, or the table entry is null
    for r in routers:
        prepared = r.prepared
        if prepared.core_table is None:
            continue
        for tile, core in prepared._core_refs.items():
            assert prepared.core_table[tile] == ct.addressof(core.page)
            assert cache.transit_cache.get(('core', tile), (0, None))[1] is core
        assert not prepared._core_dropped and not prepared._in_native
    # a thread router that goes away returns its share of the budget
    del routers, r, prepared
    gc.collect()
    assert owner.page_budget == before


def test_shared_cache_holds_each_piece_once(grid):
    store, params = grid['store'], grid['params']
    owner = NativeTileRouter(store, params, pages=grid['v2'], cache_bytes=8_000_000)
    other = owner.thread_router(shared_cache=True)
    items = work(12, seed=9)
    from opennav.tiles import fileio
    _, files0 = fileio.snapshot()
    first = [outcome(owner, o, d, w) for o, d, w in items]
    reads = owner.prepared.reads + owner.prepared.transit_reads
    assert reads > 0
    # the native reads (snap blocks, search cores, unpack and detail blocks) are in the logical read counters
    grew = fileio.by_file_since(files0)
    snap = owner.snap_pages.stats()
    assert snap['reads'] > 0 and grew['snap.bin'] == {'reads': snap['reads'], 'bytes': snap['bytes_read']}
    assert grew['transit.bin']['bytes'] == owner.prepared.transit_bytes_read
    second = [outcome(other, o, d, w) for o, d, w in items]   # everything is already cached by `owner`
    assert first == second
    assert other.prepared.reads == other.prepared.transit_reads == 0
    assert other.snap_pages.stats()['reads'] == 0 and other.snap_pages.stats()['hits'] > 0   # one snap LRU
    assert other.prepared.hits + other.prepared.transit_hits > 0
    # a private thread router (the WP1 default) reads everything again
    private = owner.thread_router()
    assert private.prepared.cache is not owner.prepared.cache
    assert [outcome(private, o, d, w) for o, d, w in items] == first
    assert private.prepared.reads > 0


def test_shared_cache_refuses_without_room_or_owner(grid, monkeypatch):
    store, params = grid['store'], grid['params']
    with pytest.raises(ValueError):
        NativeTileRouter(store, params, pages=grid['v1'], cache_bytes=1_000_000, shared_cache=True)
    tiny = NativeTileRouter(store, params, pages=grid['v1'], cache_bytes=60_000)
    before = tiny.page_budget
    shared = [tiny.thread_router(shared_cache=True) for _ in range(20)]   # share the snap LRU: no own bytes
    assert tiny.page_budget == before and all(r._own_bytes == 0 for r in shared)
    del shared
    gc.collect()
    from opennav.tiles import snap_pages
    real = snap_pages.open_snap_pages
    monkeypatch.setattr(snap_pages, 'open_snap_pages', lambda *a, share=None: real(*a))   # private snap LRUs
    held = []   # each live thread router holds its share of the budget
    with pytest.raises(ValueError):
        for _ in range(200):
            held.append(tiny.thread_router(shared_cache=True))
    assert held and tiny.page_budget >= 0 and all(r._own_bytes > 0 for r in held)


@pytest.mark.parametrize('policy', EVICTION_POLICIES)
def test_eviction_orders_route_identically(grid, policy, monkeypatch):
    store, params = grid['store'], grid['params']
    items = work(24, seed=3)
    want = [outcome(NativeTileRouter(store, params, pages=grid['v2'], cache_bytes=4_000_000), o, d, w)
            for o, d, w in items]
    monkeypatch.setenv('OPENNAV_PAGE_EVICTION', policy)
    tight = NativeTileRouter(store, params, pages=grid['v2'], cache_bytes=120_000)
    assert tight.prepared.cache.policy == policy
    assert [outcome(tight, o, d, w) for o, d, w in items] == want
    assert tight.prepared.evictions + tight.prepared.transit_evictions > 0
    assert tight.peak_page_bytes <= tight.page_budget


def test_lru_order_evicts_the_least_recently_used_of_either_kind():
    class User:
        pages = [(0, 100, ''), (0, 100, '')]
        evictions = transit_evictions = 0

        def adopt_core(self, *_):
            pass

        def drop_core(self, *_, now):
            pass
    for policy, gone in (('lru', 'page'), ('pages-first', 'page')):
        cache, by = PageCache(10_000, policy=policy), User()
        cache.users.add(by)
        cache.put_page(0, 'cols', 100)               # oldest
        cache.put_transit(('ublock', (5, 0)), 100, 'b', by)
        cache.trim(100, by)
        assert gone == 'page' and 0 not in cache.decoded and ('ublock', (5, 0)) in cache.transit_cache
    for policy, page_kept in (('lru', True), ('pages-first', False)):
        cache, by = PageCache(10_000, policy=policy), User()
        cache.users.add(by)
        cache.put_transit(('ublock', (5, 0)), 100, 'b', by)   # oldest
        cache.put_page(1, 'cols', 100)               # a hot page, used after the transit entry
        cache.trim(100, by)
        assert (1 in cache.decoded) == page_kept
        assert (('ublock', (5, 0)) in cache.transit_cache) != page_kept


def test_segmented_order_protects_reused_transit_entries_only():
    class User:
        pages = [(0, 100, ''), (0, 100, '')]
        evictions = transit_evictions = 0

        def adopt_core(self, *_):
            pass

        def drop_core(self, *_, now):
            pass
    a, b, c = ('ublock', (5, 0)), ('ublock', (5, 1)), ('detail', (6, 0))
    cache, by = PageCache(10_000, policy='segmented'), User()
    cache.users.add(by)
    cache.put_transit(a, 100, 'a', by)          # oldest, then used again: protected
    cache.touch_transit(a)
    cache.put_page(0, 'cols', 100)
    cache.put_transit(b, 100, 'b', by)          # newest, used once
    cache.trim(200, by)                         # the least recent unprotected entry: the page
    assert 0 not in cache.decoded and a in cache.transit_cache and b in cache.transit_cache
    cache.put_page(1, 'cols', 100)              # a page used after b: b goes first
    cache.trim(200, by)
    assert 1 in cache.decoded and b not in cache.transit_cache and a in cache.transit_cache
    cache.trim(100, by)                         # protected entries go last
    assert 1 not in cache.decoded and list(cache.transit_cache) == [a]
    # the protected segment holds at most SEGMENTED_PROTECTED of the budget: its oldest entry is demoted
    cache, by = PageCache(250, policy='segmented'), User()
    cache.users.add(by)
    for key in (a, b, c):
        cache.put_transit(key, 100, key, by)
        cache.touch_transit(key)
    assert list(cache._protected) == [b, c] and list(cache._probation) == [a] and cache._protected_bytes == 200
    cache.trim(200, by)
    assert a not in cache.transit_cache and cache.transit_resident == 200


def test_file_counters_are_exact_under_threads(tmp_path):
    from opennav.tiles import fileio
    path = tmp_path / 'f.bin'
    path.write_bytes(bytes(range(256)) * 64)
    before, _ = fileio.snapshot()

    def body():
        with fileio.BoundedReader(path) as r:
            for k in range(2000):
                r.read_at(k % 100, 7)
    threads = [threading.Thread(target=body) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    after, by_file = fileio.snapshot()
    assert after['reads'] - before['reads'] == 12_000 and after['bytes'] - before['bytes'] == 84_000
    assert by_file['f.bin'][0] >= 12_000


def test_ledger_is_exact_under_threads():
    from opennav.measure.ledger import Ledger
    led = Ledger()

    def body(t):
        for k in range(5000):
            led.set('pages', (t, k % 7), k)
            led.add('scratch', t, 1)
    threads = [threading.Thread(target=body, args=(t,)) for t in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    rep = led.report()['lines']
    assert rep['scratch']['current'] == 4 * 5000
    assert rep['pages']['current'] == 4 * sum(max(k for k in range(5000) if k % 7 == j) for j in range(7))
    assert led.total == rep['scratch']['current'] + rep['pages']['current']


def test_workload_threads_count_a_failed_thread_and_route_the_rest():
    """A thread that fails outside a trip (here a MemoryError) is reported in `fatal`; the trips it had not
    finished stay unrouted and the other thread takes the rest of the schedule."""
    from opennav.measure.ledger import Ledger
    from opennav.measure.workload import ResultTable, TripTable, make_schedule, run_threads

    trips = TripTable()
    for i in range(40):
        trips.append(str(i), (33.0 + i * 1e-3, 0.0), (33.1, 0.01), '2026-01-01T08:00:00+00:00')

    class Engine:
        def __init__(self, fail_at=None):
            self.stages, self.fail_at, self.calls = {}, fail_at, 0

        def route(self, o, d, when):
            time.sleep(0.002)   # like a native call: the GIL is released, so both threads get pieces
            self.calls += 1
            if self.calls == self.fail_at:
                raise MemoryError('refused')
            return o[0] * 1000, 60.0
    results = ResultTable(len(trips))
    sched, _ = make_schedule(trips, 'input', 2, 5)
    out = run_threads([Engine(), Engine(fail_at=3)], trips, results, sched, Ledger())
    assert len(out['fatal']) == 1 and 'thread 1: MemoryError' in out['fatal'][0]
    missing = sum(s == ResultTable.MISSING for s in results.status)
    ok = sum(s == ResultTable.OK for s in results.status)
    assert ok + missing == 40 and 1 <= missing <= 5 and ok >= 35
    for i in range(40):
        if results.status[i] == ResultTable.OK:
            assert results.distance[i] == (33.0 + i * 1e-3) * 1000
