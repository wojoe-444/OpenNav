"""Compact (v2) sidecars and landmark (ALT) bound settling: the same routes as v1, bit for bit, and fail closed."""
import ctypes as ct
import json
from dataclasses import replace
from datetime import timedelta
import os
import random
import shutil

import numpy as np
import pytest

from opennav.engine.graph import build_graph
from opennav.engine.profile import CostModel, Params
from opennav.engine.search import Router
from opennav.tiles import SnapError, TileIntegrityError, TileStore, build_tiles
from opennav.tiles import compact
from opennav.tiles.compact import convert_sidecar
from opennav.tiles.native import NativeTileRouter, tile_library_path
from opennav.tiles.native_pages import prepare_landmarks, prepare_pages
from opennav.tiles.snap import write_snap_order
from test_tiles import WHEN, grid_rows, oracle_route, write_parquet


@pytest.fixture(scope='module', autouse=True)
def native_library():
    path = tile_library_path()
    if not os.environ.get('OPENNAV_TILE_LIBRARY') and (
            not path.is_file() or not hasattr(ct.PyDLL(str(path)), 'opennav_tiles_unpack_blocks_v1')):
        pytest.skip('build native tiled release library first (native/tiles.md)')


@pytest.fixture(scope='module')
def grid(tmp_path_factory):
    tmp = tmp_path_factory.mktemp('compact')
    rows, _ = grid_rows(random.Random(31), nx=12, ny=10)
    for row in rows:  # a quiet residential north: tiles without traffic (every urban weight 0)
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
    plain = tmp / 'v1-plain'  # no landmarks: the reference search order
    shutil.copytree(v1, plain)
    prepare_landmarks(store, plain, params, count=0)
    return dict(tmp=tmp, g=graph, params=params, store=store, v1=v1, plain=plain,
                oracle=Router(graph, CostModel(graph, params)))


def _convert(grid, name, monkeypatch, detail_edges=8, block_bytes=300):
    monkeypatch.setattr(compact, 'DETAIL_EDGES', detail_edges)
    out = grid['tmp'] / name
    if not out.exists():
        convert_sidecar(grid['store'], grid['v1'], out, grid['params'], block_bytes=block_bytes)
    return out


def _queries(rng, count):
    def point():
        return 33 + rng.uniform(0, 0.036), -0.018 + rng.uniform(0, 0.044)
    for index in range(count):
        traffic = index % 4 != 0
        yield point(), point(), (WHEN + timedelta(minutes=index * 53) if traffic else None), traffic


def test_compact_and_landmarks_match_v1_bit_for_bit(grid, monkeypatch):
    store, params = grid['store'], grid['params']
    pages = _convert(grid, 'v2', monkeypatch)
    stats = convert_sidecar(store, grid['v1'], grid['tmp'] / 'v2-default', params)  # default block sizes
    assert stats['pages_v2'] + stats['details'] < stats['pages_v1']
    assert stats['static_pages'] and stats['static_cores'] and stats['unpack_blocks']
    budgets = (0, 48_000, 4_000_000)
    # the reference: v1, no landmarks, same budget (a budget below the bound graph searches without bounds)
    references = [NativeTileRouter(store, params, pages=grid['plain'], cache_bytes=b) for b in budgets]
    reference = references[-1]
    assert reference.prepared.landmarks == 0
    landmarks_v1 = NativeTileRouter(store, params, pages=grid['v1'], cache_bytes=4_000_000)
    assert landmarks_v1.prepared.landmarks > 0
    routers = [landmarks_v1] + [NativeTileRouter(store, params, pages=pages, cache_bytes=b) for b in budgets]
    expect = [reference] + references
    assert all(r.prepared.compact for r in routers[1:]) and routers[-1].prepared.landmarks > 0
    compared = 0
    for origin, destination, when, traffic in _queries(random.Random(7), 40):
        source, target = reference.snap(*origin), reference.snap(*destination)
        if source.tie or target.tie:
            continue
        try:
            want = reference.search(source, target, when, traffic=traffic)
        except SnapError:
            for router in routers:
                with pytest.raises(SnapError):
                    router.search(source, target, when, traffic=traffic)
            continue
        oracle = oracle_route(grid, origin, destination, when, traffic)
        assert [ref.key for ref in want.edges] == oracle['keys']
        for router, base in zip(routers, expect):
            got = router.search(source, target, when, traffic=traffic)
            assert got.edges == want.edges
            assert (got.cost, got.distance_m, got.duration_s) == (want.cost, want.distance_m, want.duration_s)
            # the same route, fractions and swept tiles; only the label count (`states`) may differ, because with
            # landmarks the in-tile exit bound prunes less (it is still a valid bound: see `exit_bound`)
            assert replace(got, states=0) == replace(base.search(source, target, when, traffic=traffic), states=0)
        compared += 1
    assert compared >= 15
    warm = routers[-1].prepared
    assert warm.detail_reads > 0 and warm.transit_reads > 0
    tight = routers[2]
    assert tight.peak_page_bytes <= tight.page_budget
    assert routers[1].peak_page_bytes == 0 and routers[1].prepared.total_resident == 0
    # the compact sidecar reads fewer bytes than v1 for the same queries
    v1_bytes = landmarks_v1.prepared.bytes_read + landmarks_v1.prepared.transit_bytes_read
    v2_bytes = warm.bytes_read + warm.transit_bytes_read
    assert v2_bytes < v1_bytes


def test_compact_fails_closed(grid, monkeypatch):
    store, params = grid['store'], grid['params']
    pages = _convert(grid, 'v2-tamper', monkeypatch)
    router = NativeTileRouter(store, params, pages=pages, cache_bytes=0)
    rng = random.Random(3)
    for origin, destination, when, traffic in _queries(rng, 40):
        source, target = router.snap(*origin), router.snap(*destination)
        try:
            route = router.search(source, target, when, traffic=traffic)
        except SnapError:
            continue
        if route.tiles_touched >= 3:
            break
    else:
        pytest.fail('no multi-tile route')
    for name in ('details.bin', 'transit.bin'):
        path = pages / name
        original = path.read_bytes()
        failures = 0
        # flip one byte in each of several places: every flip that the query reads must fail closed
        for at in np.linspace(0, len(original) - 1, 24).astype(int).tolist():
            data = bytearray(original)
            data[at] ^= 0x41
            path.write_bytes(bytes(data))
            fresh = NativeTileRouter(store, params, pages=pages, cache_bytes=0)
            try:
                got = fresh.search(source, target, when, traffic=traffic)
            except TileIntegrityError:
                failures += 1
                continue
            assert (got.edges, got.cost, got.duration_s) == (route.edges, route.cost, route.duration_s)
        path.write_bytes(original)
        assert failures > 0, name
    path = pages / 'landmarks.bin'
    original = path.read_bytes()
    path.write_bytes(original[:-8] + bytes(8))
    with pytest.raises(TileIntegrityError, match='landmark'):
        NativeTileRouter(store, params, pages=pages)
    path.write_bytes(original)
    path = pages / 'details.bin'
    original = path.read_bytes()
    path.write_bytes(original[:-1])
    with pytest.raises(TileIntegrityError):
        NativeTileRouter(store, params, pages=pages)
    path.write_bytes(original)


# ---- WP-D: parallel conversion, direct-v2 preparation, bounds on a v2 sidecar (byte identity) ----------------
def _files(directory):
    return {p.name: p.read_bytes() for p in sorted(directory.iterdir()) if p.is_file()}


def test_parallel_convert_is_byte_identical(grid):
    store, params, tmp = grid['store'], grid['params'], grid['tmp']
    serial, parallel = tmp / 'wpd-serial', tmp / 'wpd-parallel'
    a = convert_sidecar(store, grid['v1'], serial, params, block_bytes=300)
    b = convert_sidecar(store, grid['v1'], parallel, params, block_bytes=300, workers=2)
    assert a == b and a['unpack_blocks'] > store.n_tiles  # several blocks per tile: offsets move
    assert _files(serial) == _files(parallel)


@pytest.mark.parametrize('workers,detail_edges', [(1, 8), (2, compact.DETAIL_EDGES)])
def test_direct_v2_prepare_equals_prepare_then_convert(grid, monkeypatch, workers, detail_edges):
    """`prepare_pages(compact_pages=True)` writes the files `prepare_pages` + `convert_sidecar` write, static
    tiles included (their traffic columns are rebuilt as zeros for bounds and transit cores)."""
    monkeypatch.setattr(compact, 'DETAIL_EDGES', detail_edges)
    store, params, tmp = grid['store'], grid['params'], grid['tmp']
    ref, direct = tmp / f'wpd-ref-{workers}', tmp / f'wpd-direct-{workers}'
    convert_sidecar(store, grid['v1'], ref, params)
    stats = prepare_pages(store, direct, params, fine_bounds=True, snap_index=True, transit_core=True,
                          compact_pages=True, workers=workers)
    assert stats['static_cores'] and stats['transit_tiles']
    assert _files(ref) == _files(direct)
    assert not (direct / 'details.bin').stat().st_size % 16


def test_prepare_bounds_on_a_v2_sidecar(grid):
    """New bounds computed on a v2 sidecar (its v1 pages gone) equal those computed on the v1 sidecar and then
    converted; the v1 sidecar the v2 one hard-links its bounds from is not touched."""
    from opennav.tiles.native_pages import prepare_bounds
    store, params, tmp = grid['store'], grid['params'], grid['tmp']
    v1 = tmp / 'wpd-v1-rebound'
    shutil.copytree(grid['v1'], v1)
    v2 = tmp / 'wpd-v2-rebound'
    convert_sidecar(store, v1, v2, params)
    before = _files(v1)
    a = prepare_bounds(store, v2, params, cell_deg=0.004)
    assert _files(v1) == before
    prepare_bounds(store, v1, params, cell_deg=0.004)
    ref = tmp / 'wpd-v2-ref'
    convert_sidecar(store, v1, ref, params)
    assert a['bound_groups'] and _files(ref) == _files(v2)
    # and the routes on it are those of the v1 sidecar
    r1 = NativeTileRouter(store, params, pages=v1)
    r2 = NativeTileRouter(store, params, pages=v2)
    compared = 0
    for origin, destination, when, traffic in _queries(random.Random(4), 16):
        source, target = r1.snap(*origin), r1.snap(*destination)
        try:
            want = r1.search(source, target, when, traffic=traffic)
        except SnapError:
            continue
        got = r2.search(source, target, when, traffic=traffic)
        assert got.edges == want.edges and got.cost == want.cost
        compared += 1
    assert compared >= 8


@pytest.mark.parametrize('source', ['core', 'page'])
def test_prepare_bounds_on_v2_fails_closed(grid, source):
    """WP-B: bound arcs come from a tile's search core, or from its page and detail blocks for a tile without
    one (`source='page'`: the index lists no cores). A corrupt chunk of either fails closed."""
    from opennav.tiles.native_pages import _publish_index, prepare_bounds
    store, params, tmp = grid['store'], grid['params'], grid['tmp']
    v2 = tmp / f'wpd-v2-corrupt-{source}'
    convert_sidecar(store, grid['v1'], v2, params)
    index = json.loads((v2 / 'index.json').read_text())
    if source == 'core':
        name = 'transit.bin'
        offset, size, _ = next(entry[0] for entry in index['transit_core_v2'] if entry is not None)
        at = offset + size // 2
    else:
        name = 'details.bin'
        del index['transit_core_v2']
        _publish_index(v2, index)
        at = (v2 / name).stat().st_size // 2
    data = bytearray((v2 / name).read_bytes())
    data[at] ^= 1
    (v2 / name).unlink()  # a hard link may share it with another sidecar: replace, do not edit
    (v2 / name).write_bytes(bytes(data))
    with pytest.raises(TileIntegrityError):
        prepare_bounds(store, v2, params, cell_deg=0.004)


def test_snap_v2_sidecar_of_a_compact_sidecar_keeps_every_file(grid, monkeypatch):
    """`benchmarks.snap_v2 sidecar` on a compact (v2) sidecar: every file but snap.bin is carried over (details.bin
    too, which an earlier version dropped), the parallel writer keeps tile order, and the routes are unchanged."""
    from benchmarks import snap_v2

    store, params = grid['store'], grid['params']
    pages = _convert(grid, 'v2-snap', monkeypatch)
    out = {}
    for workers in (1, 2):
        dst = grid['tmp'] / f'v2-snap-v2-w{workers}'
        snap_v2.main(['sidecar', str(store.root), str(pages), str(dst), '--workers', str(workers)])
        carried = {p.name for p in pages.glob('*.bin')} - {'snap.bin'}
        assert 'details.bin' in carried
        for name in carried:
            assert (dst / name).read_bytes() == (pages / name).read_bytes(), name
        out[workers] = dst
    assert (out[1] / 'snap.bin').read_bytes() == (out[2] / 'snap.bin').read_bytes()
    assert (out[1] / 'index.json').read_text() == (out[2] / 'index.json').read_text()
    base = NativeTileRouter(store, params, pages=pages, cache_bytes=4_000_000)
    native = NativeTileRouter(store, params, pages=out[2], cache_bytes=4_000_000)
    assert native.prepared.compact
    compared = 0
    for origin, destination, when, traffic in _queries(random.Random(11), 30):
        source, target = base.snap(*origin), base.snap(*destination)
        assert native.snap(*origin) == source and native.snap(*destination) == target
        if source.tie or target.tie:
            continue
        try:
            want = base.search(source, target, when, traffic=traffic)
        except SnapError:
            continue
        got = native.search(source, target, when, traffic=traffic)
        assert got.edges == want.edges and (got.cost, got.duration_s) == (want.cost, want.duration_s)
        compared += 1
    assert compared >= 10
