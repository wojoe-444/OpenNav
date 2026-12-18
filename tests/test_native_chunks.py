"""The native chunk store (`native/src/chunks.rs`, review 2 WP-C) and v3 search cores: the kernel reads, checks
and caches search cores, unpack and detail blocks itself. Routes stay identical, bit for bit, to the Python
readers, at every budget and with thread routers on one cache; v3 cores hold v2's values; a sidecar fails
closed on any changed byte a query reads."""
import ctypes as ct
from datetime import timedelta
import os
import random

import numpy as np
import pytest

from opennav.engine.graph import build_graph
from opennav.engine.profile import Params
from opennav.tiles import SnapError, TileIntegrityError, TileStore, build_tiles
from opennav.tiles import compact
from opennav.tiles.compact import convert_sidecar, core_v2_to_v3, decode_core_v3, decode_tile, upgrade_sidecar
from opennav.tiles.native import NativeTileRouter, tile_library_path
from opennav.tiles.native_pages import _read_index, native_chunks_enabled, prepare_pages
from opennav.tiles.snap import write_snap_order
from test_native_shared_cache import run_threads
from test_native_wp1 import outcome
from test_tiles import WHEN, grid_rows, write_parquet


@pytest.fixture(scope='module', autouse=True)
def native_library():
    path = tile_library_path()
    if not os.environ.get('OPENNAV_TILE_LIBRARY') and (
            not path.is_file() or not hasattr(ct.PyDLL(str(path)), 'opennav_chunks_open_v1')):
        pytest.skip('build native tiled release library first (native/tiles.md)')


@pytest.fixture(scope='module')
def grid(tmp_path_factory):
    tmp = tmp_path_factory.mktemp('chunks')
    rows, _ = grid_rows(random.Random(17), nx=12, ny=10)
    for row in rows:  # a quiet residential north: static cores (no traffic columns)
        if int(row['id'].rsplit('_', 1)[1]) >= 5:
            row['class'] = 'residential'
    graph = build_graph(write_parquet(rows, tmp / 'grid.parquet'))
    params = Params(dir_weight=0.6, urban_radius_m=150.0)
    root = tmp / 'pkg'
    build_tiles(graph, root, params=params, tile_target_edges=25)
    write_snap_order(graph, root)
    store = TileStore(root)
    v1 = tmp / 'v1'
    prepare_pages(store, v1, params, fine_bounds=True, snap_index=True, transit_core=True)
    mp = pytest.MonkeyPatch()
    mp.setattr(compact, 'DETAIL_EDGES', 8)   # many detail blocks (readers check the block size: kept to the end)
    v2 = tmp / 'v2'
    convert_sidecar(store, v1, v2, params, block_bytes=300)
    v3 = tmp / 'v3'
    stats = upgrade_sidecar(store, v2, v3, params)
    yield dict(tmp=tmp, store=store, params=params, v1=v1, v2=v2, v3=v3, stats=stats)
    mp.undo()


def _items(n, seed):
    rng = random.Random(seed)

    def point():
        return 33 + rng.uniform(0, 0.036), -0.018 + rng.uniform(0, 0.044)
    return [(point(), point(), WHEN + timedelta(minutes=47 * k)) for k in range(n)]


def test_v3_cores_hold_v2_values(grid):
    store, params = grid['store'], grid['params']
    index = _read_index(store, grid['v2'], params)
    index3 = _read_index(store, grid['v3'], params)
    assert index3['format'] == compact.FORMAT_V3 and index3.get('transit_core_v2') is None
    data2, data3 = (grid['v2'] / 'transit.bin').read_bytes(), (grid['v3'] / 'transit.bin').read_bytes()
    stats, seen = grid['stats'], 0
    assert stats['cores'] > 0 and stats['static_cores'] > 0 and stats['core_bytes_v3'] < stats['core_bytes_v2']
    for pair, pair3 in zip(index['transit_core_v2'], index3['transit_core_v3']):
        assert (pair is None) == (pair3 is None)
        if pair is None:
            continue
        (at, size, _), (first, total) = pair
        (at3, size3, _), (first3, total3) = pair3
        assert total3 == total and data3[first3:first3 + total3] == data2[first:first + total]   # blocks verbatim
        blob = data2[at:at + size]
        v3 = data3[at3:at3 + size3]
        assert v3 == core_v2_to_v3(blob, first) and size3 < size
        header, cols = decode_tile(blob)
        header3, cols3 = decode_core_v3(v3)
        for key in ('orig_edges', 'core_edges', 'ghosts'):
            assert header3[key] == header[key]
        for key in ('arc_off', 'arc_out', 'c0', 'dst_tile', 'dst_slot', 'ub_root', 'ub_sha'):
            assert np.array_equal(cols3[key], cols[key]), key
            if cols[key].dtype.kind == 'f':
                assert cols3[key].tobytes() == np.asarray(cols[key], dtype='<f8').tobytes()   # bit for bit
        if not header.get('static'):
            assert cols3['ca'].tobytes() == np.asarray(cols['ca'], '<f8').tobytes()
            assert cols3['cb'].tobytes() == np.asarray(cols['cb'], '<f8').tobytes()
        assert np.array_equal(cols3['ub_rel'], np.concatenate([[0], np.cumsum(cols['ub_size'])]))
        seen += 1
    assert seen == stats['cores']


def _files(directory):
    return {f.name: f.read_bytes() for f in sorted(directory.iterdir())}


def test_every_conversion_path_writes_the_same_v3_sidecar(grid, tmp_path):
    """v1 -> v3 (`convert_sidecar(core_format=3)`), v2 -> v3 (`upgrade_sidecar`) and the direct v3 prepare
    (`prepare_pages(compact_pages=3)`) write the same bytes. (Workers convert cores to v3 in the writer, in this
    process, so `workers > 1` gives the same bytes as the v2 path it extends: test_native_compact.py.)"""
    store, params = grid['store'], grid['params']
    converted = tmp_path / 'converted'
    a = convert_sidecar(store, grid['v1'], converted, params, block_bytes=300, core_format=3)
    assert a['cores_v3'] == grid['stats']['core_bytes_v3'] < a['cores_v2'] == grid['stats']['core_bytes_v2']
    assert _files(converted) == _files(grid['v3'])
    ref, direct = tmp_path / 'ref', tmp_path / 'direct'
    convert_sidecar(store, grid['v1'], ref, params, core_format=3)
    stats = prepare_pages(store, direct, params, fine_bounds=True, snap_index=True, transit_core=True,
                          compact_pages=3)
    assert stats['transit_core_bytes'] == a['cores_v3'] or block_bytes_differ(a, stats)
    assert _files(ref) == _files(direct)


def block_bytes_differ(converted, prepared):
    """The direct prepare above uses the default unpack block size, the first conversion 300 bytes."""
    return converted['unpack_blocks'] != prepared['unpack_blocks']


@pytest.mark.parametrize('budget', [0, 60_000, 4_000_000])
def test_native_store_routes_like_python_readers(grid, budget, monkeypatch):
    store, params = grid['store'], grid['params']
    items = _items(30, seed=budget % 97)
    monkeypatch.setenv('OPENNAV_NATIVE_CHUNKS', '0')
    python = NativeTileRouter(store, params, pages=grid['v2'], cache_bytes=budget)
    assert python.prepared.chunks is None
    want = [outcome(python, o, d, w) for o, d, w in items]
    assert sum(isinstance(x[0], float) for x in want) >= 15
    with pytest.raises(Exception, match='v3'):
        NativeTileRouter(store, params, pages=grid['v3'], cache_bytes=budget)   # v3 cores need the store
    monkeypatch.delenv('OPENNAV_NATIVE_CHUNKS')
    for pages in (grid['v2'], grid['v3']):
        router = NativeTileRouter(store, params, pages=pages, cache_bytes=budget)
        assert router.prepared.chunks is not None and native_chunks_enabled(router.library)
        assert [outcome(router, o, d, w) for o, d, w in items] == want
        assert router.peak_page_bytes <= max(router.page_budget, 0) or budget == 0
        if budget == 4_000_000:
            assert router.prepared.transit_reads > 0 and router.prepared.transit_hits > 0
        if budget == 60_000:
            assert router.prepared.evictions + router.prepared.transit_evictions > 0
    # v3 reads fewer transit bytes for the same work
    a = NativeTileRouter(store, params, pages=grid['v2'], cache_bytes=budget)
    b = NativeTileRouter(store, params, pages=grid['v3'], cache_bytes=budget)
    for router in (a, b):
        for o, d, w in items:
            outcome(router, o, d, w)
    assert b.prepared.transit_bytes_read < a.prepared.transit_bytes_read


@pytest.mark.parametrize('sidecar', ['v2', 'v3'])
def test_native_store_threads_on_one_cache(grid, sidecar):
    store, params = grid['store'], grid['params']
    items = _items(24, seed=11)
    reference = NativeTileRouter(store, params, pages=grid[sidecar], cache_bytes=4_000_000)
    want = [outcome(reference, o, d, w) for o, d, w in items]
    owner = NativeTileRouter(store, params, pages=grid[sidecar], cache_bytes=150_000)
    routers = [owner] + [owner.thread_router(shared_cache=True) for _ in range(2)]
    assert all(r.prepared.chunks is owner.prepared.chunks for r in routers)   # one store for the cache
    for got in run_threads(routers, items):
        assert all(run == want for run in got)
    cache = owner.prepared.cache
    assert sum(r.prepared.transit_evictions + r.prepared.evictions for r in routers) > 0
    assert cache.total <= owner.page_budget and not cache.queries
    state = cache.native.state()
    assert state['resident'] <= state['budget'] and state['resident'] == cache.native.resident


def test_v3_fails_closed(grid, tmp_path):
    store, params = grid['store'], grid['params']
    pages = tmp_path / 'v3'
    pages.mkdir()
    for f in grid['v3'].iterdir():   # a private copy (the upgrade hard-links the shared files)
        (pages / f.name).write_bytes(f.read_bytes())
    router = NativeTileRouter(store, params, pages=pages, cache_bytes=0)
    for origin, destination, when in _items(40, seed=5):
        try:
            source, target = router.snap(*origin), router.snap(*destination)
            route = router.search(source, target, when)
        except SnapError:
            continue
        if route.tiles_touched >= 3:
            break
    else:
        pytest.fail('no multi-tile route')
    for name in ('transit.bin', 'details.bin'):
        path = pages / name
        original = path.read_bytes()
        failures = 0
        for at in np.linspace(0, len(original) - 1, 24).astype(int).tolist():
            data = bytearray(original)
            data[at] ^= 0x41
            path.write_bytes(bytes(data))
            fresh = NativeTileRouter(store, params, pages=pages, cache_bytes=0)
            try:
                got = fresh.search(source, target, when)
            except TileIntegrityError:
                failures += 1
                continue
            assert (got.edges, got.cost, got.duration_s) == (route.edges, route.cost, route.duration_s)
        path.write_bytes(original)
        assert failures > 0, name


def test_prepare_bounds_on_a_v3_sidecar(grid, tmp_path):
    """The bound graph built from v3 cores (`bounds_prep` decodes them to v2's columns) is v2's, byte for byte."""
    from opennav.tiles.native_pages import prepare_bounds
    store, params = grid['store'], grid['params']
    copies = {}
    for name in ('v2', 'v3'):   # private copies: the v3 sidecar hard-links v2's bounds and landmarks
        copies[name] = tmp_path / name
        copies[name].mkdir()
        for f in grid[name].iterdir():
            (copies[name] / f.name).write_bytes(f.read_bytes())
    stats = {name: prepare_bounds(store, path, params, cell_deg=0.004, major_cell_deg=0.001)
             for name, path in copies.items()}
    assert stats['v2']['bound_core_tiles'] == stats['v3']['bound_core_tiles'] > 0
    for f in ('bounds.bin', 'landmarks.bin'):
        assert (copies['v2'] / f).read_bytes() == (copies['v3'] / f).read_bytes()
    router = NativeTileRouter(store, params, pages=copies['v3'], cache_bytes=4_000_000)
    reference = NativeTileRouter(store, params, pages=copies['v2'], cache_bytes=4_000_000)
    for o, d, w in _items(10, seed=21):
        assert outcome(router, o, d, w) == outcome(reference, o, d, w)


def test_segmented_order_uses_the_python_readers(grid, monkeypatch):
    """The store implements 'pages-first' and 'lru'; under WP-E's opt-in 'segmented' order a v2 sidecar uses the
    Python readers (same routes) and a v3 sidecar refuses to open."""
    store, params = grid['store'], grid['params']
    items = _items(12, seed=4)
    want = [outcome(NativeTileRouter(store, params, pages=grid['v2'], cache_bytes=60_000), o, d, w)
            for o, d, w in items]
    monkeypatch.setenv('OPENNAV_PAGE_EVICTION', 'segmented')
    router = NativeTileRouter(store, params, pages=grid['v2'], cache_bytes=60_000)
    assert router.prepared.chunks is None and router.prepared.cache.policy == 'segmented'
    assert [outcome(router, o, d, w) for o, d, w in items] == want
    with pytest.raises(Exception, match='eviction order'):
        NativeTileRouter(store, params, pages=grid['v3'], cache_bytes=60_000)
