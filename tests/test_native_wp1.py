"""WP1 (#56): weak-component refusal of unreachable trips, the reused native workspace, one bound-graph copy with
rounded-down f32 weights, and no silent bounds drop. Every check compares routes bit for bit."""
import ctypes as ct
from datetime import timedelta
import os
import random

import numpy as np
import pytest

from opennav.engine.graph import build_graph
from opennav.engine.profile import Params
from opennav.tiles import SearchLimitError, SnapError, TileStore, build_tiles
from opennav.tiles.keys import TileError
from opennav.tiles.native import NativeTileRouter, tile_library_path
from opennav.tiles.native_pages import prepare_components, prepare_pages
from test_engine import seg
from test_tiles import WHEN, grid_rows, write_parquet


@pytest.fixture(scope='module', autouse=True)
def native_library():
    path = tile_library_path()
    if not os.environ.get('OPENNAV_TILE_LIBRARY') and (
            not path.is_file() or not hasattr(ct.PyDLL(str(path)), 'opennav_tiles_v2_begin_v1')):
        pytest.skip('build native tiled release library first (native/tiles.md)')


def island_rows(nx=5, ny=3, step=0.004, lat0=33.06, lon0=-0.006):
    """A small two-way grid, about 4 km north of `grid_rows`' grid and not connected to it."""
    pt = lambda i, j: (lon0 + i * step, lat0 + j * step)  # noqa: E731
    rows = []
    for j in range(ny):
        for i in range(nx):
            for di, dj, tag in ((1, 0, 'h'), (0, 1, 'v')):
                if i + di < nx and j + dj < ny:
                    rows.append(seg(f'is{tag}{i}_{j}', [pt(i, j), pt(i + di, j + dj)],
                                    [(f'i{i}_{j}', 0), (f'i{i + di}_{j + dj}', 1)]))
    return rows


@pytest.fixture(scope='module')
def islands(tmp_path_factory):
    d = tmp_path_factory.mktemp('wp1')
    rows, _ = grid_rows(random.Random(3))
    graph = build_graph(write_parquet(rows + island_rows(), d / 'grid.parquet'))
    params = Params()
    root = d / 'pkg'
    build_tiles(graph, root, params=params, tile_target_edges=25)
    store = TileStore(root)
    with_components, without = d / 'with', d / 'without'
    prepare_pages(store, with_components, params, transit_core=True)
    prepare_pages(store, without, params, transit_core=True, components=False)
    return dict(store=store, params=params, with_components=with_components, without=without, d=d)


def main_point(rng):
    return 33 + rng.uniform(0, 0.024), -0.018 + rng.uniform(0, 0.032)


def island_point(rng):
    return 33.06 + rng.uniform(0, 0.008), -0.006 + rng.uniform(0, 0.016)


def outcome(router, origin, destination, when):
    try:
        route = router.route(origin, destination, when)
    except (SnapError, SearchLimitError) as error:
        return type(error).__name__, str(error)
    return (route.cost, [e.key for e in route.edges], route.distance_m, route.duration_s, route.start_frac,
            route.end_frac)


def test_weak_components_refuse_unreachable_trips_exactly(islands):
    store, params = islands['store'], islands['params']
    pruned = NativeTileRouter(store, params, pages=islands['with_components'], cache_bytes=300_000)
    plain = NativeTileRouter(store, params, pages=islands['without'], cache_bytes=300_000)
    comps = pruned.prepared.components
    assert comps is not None and plain.prepared.components is None
    assert comps.count >= 2
    # the island spans more than one tile, so the plain search crosses tiles before it fails
    island_tiles = {t for t in range(store.n_tiles) if comps.default[t] or comps.off[t + 1] > comps.off[t]}
    assert len(island_tiles) >= 2
    rng = random.Random(41)
    kinds = [(main_point, island_point)] * 6 + [(island_point, main_point)] * 6 + \
            [(island_point, island_point)] * 6 + [(main_point, main_point)] * 6
    refused = 0
    for index, (o, d) in enumerate(kinds):
        origin, destination = o(rng), d(rng)
        when = WHEN + timedelta(hours=5 * index)
        before = pruned.unreachable_pruned
        want = outcome(plain, origin, destination, when)
        got = outcome(pruned, origin, destination, when)
        assert got == want
        cross = o is not d
        assert (pruned.unreachable_pruned > before) == cross
        if cross:
            assert want[0] == 'NoRouteError' and 'no route' in want[1]
            refused += 1
    assert refused == 12 and plain.unreachable_pruned == 0


def test_components_rebuild_is_byte_identical_and_fails_closed(islands, tmp_path):
    store, params = islands['store'], islands['params']
    blob = (islands['with_components'] / 'components.bin').read_bytes()
    copy = tmp_path / 'copy'
    copy.mkdir()
    for f in islands['without'].iterdir():
        (copy / f.name).write_bytes(f.read_bytes())
    stats = prepare_components(store, copy, params, workers=2)
    assert stats['components'] >= 2
    assert (copy / 'components.bin').read_bytes() == blob
    router = NativeTileRouter(store, params, pages=copy, cache_bytes=300_000)
    assert router.prepared.components is not None
    data = bytearray(blob)
    data[-1] ^= 1
    (copy / 'components.bin').write_bytes(bytes(data))
    with pytest.raises(TileError, match='weak component'):
        NativeTileRouter(store, params, pages=copy, cache_bytes=300_000)
    (copy / 'components.bin').unlink()
    with pytest.raises(TileError, match='components.bin'):
        NativeTileRouter(store, params, pages=copy, cache_bytes=300_000)


def test_reused_workspace_matches_a_fresh_one(islands):
    """One router reuses its native search state across queries (including after no-route and state-limit
    failures); every result, label count and kernel counter equals a fresh router per query."""
    store, params, pages = islands['store'], islands['params'], islands['without']
    reused = NativeTileRouter(store, params, pages=pages, cache_bytes=300_000)
    rng = random.Random(7)
    picks = [main_point, main_point, island_point, main_point]
    for index in range(30):
        origin, destination = rng.choice(picks)(rng), rng.choice(picks)(rng)
        when = WHEN + timedelta(minutes=97 * index)
        fresh = NativeTileRouter(store, params, pages=pages, cache_bytes=300_000)
        limit = 3 if index % 7 == 3 else None  # a state-limit failure in the middle of the sequence
        for router in (reused, fresh):
            router.max_states = limit or 20_000_000
        got, want = outcome(reused, origin, destination, when), outcome(fresh, origin, destination, when)
        assert got == want
        assert reused.last_kernel_stats == fresh.last_kernel_stats
        if not isinstance(got[0], str):
            assert reused.last_scratch_bytes > 0
    assert reused._workspace().handle.value  # still the same, reused state


def test_one_bound_copy_f32_weights_and_no_silent_drop(islands, monkeypatch):
    store, params, pages = islands['store'], islands['params'], islands['without']
    f32 = NativeTileRouter(store, params, pages=pages, cache_bytes=300_000)
    monkeypatch.setenv('OPENNAV_BOUND_WEIGHTS', 'f64')
    f64 = NativeTileRouter(store, params, pages=pages, cache_bytes=300_000)
    monkeypatch.delenv('OPENNAV_BOUND_WEIGHTS')
    assert f32.prepared.bounds_f32 and not f64.prepared.bounds_f32
    assert 0 < f32.prepared.bound_memory_bytes < f64.prepared.bound_memory_bytes
    # one copy: Python keeps no decoded bound arrays when the Rust graph is loaded
    assert not hasattr(f32.prepared, 'reverse') and not hasattr(f32.prepared, '_bounds_data')
    rng = random.Random(19)
    for index in range(24):
        origin, destination = main_point(rng), main_point(rng)
        when = WHEN + timedelta(hours=3 * index)
        assert outcome(f32, origin, destination, when) == outcome(f64, origin, destination, when)
    # over the budget: never silent
    size = f32.prepared.bound_bytes
    with pytest.warns(RuntimeWarning, match='bounds.bin'):
        small = NativeTileRouter(store, params, pages=pages, cache_bytes=size)
    assert small.prepared.bounds_skipped and not small.prepared.bound_bytes
    monkeypatch.setenv('OPENNAV_REQUIRE_BOUNDS', '1')
    with pytest.raises(TileError, match='bounds.bin'):
        NativeTileRouter(store, params, pages=pages, cache_bytes=size)
    assert np.isfinite(f32.prepared.bound_memory_bytes)
