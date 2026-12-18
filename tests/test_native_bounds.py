"""Bound graph from transit cores (review 2, WP-B): motorway/trunk groups and traffic deltas.

The bounds are checked as lower bounds against exact in-tile portal distances on the full pages at many minutes
(and with traffic off), and the routes against the oracle and the free-flow page-built bounds, bit for bit."""
import ctypes as ct
from dataclasses import replace
from datetime import datetime, timedelta
import os
import random
import shutil

import numpy as np
import pytest

from opennav.engine.graph import build_graph
from opennav.engine.profile import CostModel, Params
from opennav.engine.search import Router
from opennav.tiles import SnapError, TileIntegrityError, TileStore, build_tiles
from opennav.tiles import bounds_prep
from opennav.tiles.compact import convert_sidecar
from opennav.tiles.format import decode_tile, encode_tile
from opennav.tiles.keys import NONE32, sha256_bytes
from opennav.tiles.native import NativeTileRouter, tile_library_path
from opennav.tiles.native_pages import _columns, _publish_index, _read_index, prepare_bounds, prepare_pages
from test_tiles import WHEN, grid_rows, oracle_route, write_parquet


@pytest.fixture(scope='module', autouse=True)
def native_library():
    path = tile_library_path()
    if not os.environ.get('OPENNAV_TILE_LIBRARY') and (
            not path.is_file() or not hasattr(ct.PyDLL(str(path)), 'opennav_tiles_v2_set_traffic_v1')):
        pytest.skip('build native tiled release library first (native/tiles.md)')


@pytest.fixture(scope='module')
def grid(tmp_path_factory):
    """A grid with traffic in the south (motorway and trunk rows, an urban core) and a quiet north."""
    tmp = tmp_path_factory.mktemp('bounds')
    rng = random.Random(41)
    rows, _ = grid_rows(rng, nx=12, ny=10)
    for row in rows:
        j = int(row['id'].rsplit('_', 1)[1])
        if j >= 6:
            row['class'] = 'residential'
        elif row['id'].startswith('sh') and j in (1, 3):
            row['class'] = 'motorway' if j == 1 else 'trunk'
    graph = build_graph(write_parquet(rows, tmp / 'grid.parquet'))
    params = Params(dir_weight=0.6, urban_radius_m=400.0)
    root = tmp / 'pkg'
    build_tiles(graph, root, params=params, tile_target_edges=25)
    store = TileStore(root)
    plain = tmp / 'plain'  # page-built free-flow bounds, no landmarks: the reference
    prepare_pages(store, plain, params, fine_bounds=True, transit_core=True, landmarks=0)
    v1 = tmp / 'v1'
    shutil.copytree(plain, v1)
    stats = prepare_bounds(store, v1, params, cell_deg=0.005, major_cell_deg=0.001, workers=1)
    v2 = tmp / 'v2'
    convert_sidecar(store, v1, v2, params)
    # convert_sidecar links bounds.bin from v1; rebuild them from the v2 cores (they must be the same bytes)
    v2_stats = prepare_bounds(store, v2, params, cell_deg=0.005, major_cell_deg=0.001, workers=2)
    return dict(tmp=tmp, g=graph, params=params, store=store, plain=plain, v1=v1, v2=v2, stats=stats,
                v2_stats=v2_stats, oracle=Router(graph, CostModel(graph, params)))


def _minutes():
    """Departures (or None: traffic off) over a week: every 40 minutes on Wednesday, the peak minutes, a weekend."""
    day = datetime(2026, 11, 18)  # a Wednesday
    out = [day + timedelta(minutes=m) for m in range(0, 1440, 40)]
    out += [day.replace(hour=8), day.replace(hour=17, minute=30), day.replace(hour=16, minute=31),
            datetime(2026, 11, 21, 17, 30), datetime(2026, 11, 22, 8, 0)]
    return out


def _bound_arcs(blob):
    """Per arc of a `bounds.bin`: (source group, destination group, free-flow value, d1, d2)."""
    header, cols = decode_tile(blob)
    indptr = cols['indptr'].astype(np.int64)
    dst = np.repeat(np.arange(len(indptr) - 1), np.diff(indptr))
    src = cols['indices'].astype(np.int64)
    d1 = np.zeros(len(src))
    d2 = np.zeros(len(src))
    if header.get('traffic'):
        flagged = cols['group_traffic'][src] == 1
        d1[flagged], d2[flagged] = cols['d1'], cols['d2']
    return header, cols, src, dst, cols['data'], d1, d2


def test_traffic_bounds_are_lower_bounds_at_every_minute(grid):
    """Every bound arc, with this minute's traffic deltas, is at most the exact in-tile distance on the full page
    (reweighted for that minute) from any ghost of its source group to any exit into its destination group."""
    from scipy.sparse import csr_matrix
    from scipy.sparse.csgraph import dijkstra
    store, params, v1 = grid['store'], grid['params'], grid['v1']
    stats = grid['stats']
    assert stats['bound_core_tiles'] == store.n_tiles and stats['bound_traffic_tiles'] > 0
    router = NativeTileRouter(store, params, pages=v1, cache_bytes=4_000_000)
    prepared, lib = router.prepared, router.library
    assert prepared.bounds_traffic
    header, cols, src, dst, base, d1, d2 = _bound_arcs((v1 / 'bounds.bin').read_bytes())
    assert header['traffic']['arcs'] > 0 and np.any(d1 > 0) and np.any(d2 > 0)
    owners, lookup, sizes = cols['owners'], cols['lookup'].astype(np.int64), cols['sizes'].astype(np.int64)
    bases = np.cumsum(sizes[:, 1]) - sizes[:, 1]
    index = _read_index(store, v1, params)
    pages = index['pages']
    from opennav.tiles.fileio import BoundedReader
    columns = {}
    with BoundedReader(v1 / 'pages.bin') as stream:
        for owner in range(store.n_tiles):
            columns[owner] = _columns(stream, owner, pages)
    lam = (ct.c_double * 2)()
    tightened = checked = 0
    for when in _minutes() + [None]:
        traffic = when is not None
        _, _, alpha, beta, has = prepared.peak_scalars(when or WHEN, traffic)
        assert lib.opennav_tiles_bounds_graph_lambda_v1(prepared.bounds_handle, alpha, beta, lam) == 0
        l1, l2 = (lam[0], lam[1]) if has else (0.0, 0.0)
        assert l1 >= 0 and l2 >= 0 and l1 + l2 <= 1
        bound = base + l1 * d1 + l2 * d2
        for owner in range(store.n_tiles):
            cols_t = columns[owner]
            _, _, weights = prepared.reweight(owner, cols_t, when or WHEN, traffic, lib)
            edges = int(sizes[owner, 0])
            n = edges + int(sizes[owner, 1])
            graph = csr_matrix((weights, cols_t['arc_out'], cols_t['arc_off']), shape=(n, n))
            heads, slots = cols_t['dst_tile'].astype(np.int64), cols_t['dst_slot'].astype(np.int64)
            exits = np.flatnonzero((heads != owner) & (slots != NONE32))
            if not len(exits):
                continue
            exit_group = lookup[bases[heads[exits]] + slots[exits] - sizes[heads[exits], 0]]
            local = lookup[bases[owner]:bases[owner] + sizes[owner, 1]]
            for a in np.flatnonzero(owners[src] == owner):
                sources = np.flatnonzero(local == src[a]) + edges
                dist = dijkstra(graph, indices=sources, min_only=True)[exits]
                exact = dist[exit_group == dst[a]].min()
                assert bound[a] <= exact * (1 + 1e-12) + 1e-9, (when, owner, a, bound[a], exact)
                tightened += bool(l1 * d1[a] + l2 * d2[a] > 0)
                checked += 1
    assert checked > 1000 and tightened > 50


def test_lambda_covers_every_traffic_minute(grid):
    """`l` is a valid convex weight for each of the 2,881 traffic points (and 0 with traffic off); at the PM peak
    the bound uses (almost) the full PM delta."""
    store, params = grid['store'], grid['params']
    router = NativeTileRouter(store, params, pages=grid['v1'], cache_bytes=4_000_000)
    prepared, lib = router.prepared, router.library
    (a1, b1), (a2, b2) = bounds_prep.traffic_triangle(params)
    dw = params.dir_weight
    lam = (ct.c_double * 2)()
    used = 0
    for day in (datetime(2026, 11, 18), datetime(2026, 11, 21)):
        for minute in range(1440):
            when = day + timedelta(minutes=minute)
            _, _, alpha, beta, has = prepared.peak_scalars(when, True)
            assert lib.opennav_tiles_bounds_graph_lambda_v1(prepared.bounds_handle, alpha, beta, lam) == 0
            l1, l2 = lam[0], lam[1]
            assert l1 >= 0 and l2 >= 0 and l1 + l2 <= 1
            da, db = alpha - l1 * a1 - l2 * a2, beta - l1 * b1 - l2 * b2
            assert da - dw * abs(db) >= 0  # the point dominates its triangle point along the traffic cone
            used += l1 + l2 > 0
    assert used > 2000  # nearly every minute tightens something (night: the off-peak level)
    _, _, alpha, beta, _ = prepared.peak_scalars(datetime(2026, 11, 18, 17, 30), True)
    lib.opennav_tiles_bounds_graph_lambda_v1(prepared.bounds_handle, alpha, beta, lam)
    assert lam[1] > 0.99 and lam[0] < 0.01


def _queries(rng, count):
    def point():
        return 33 + rng.uniform(0, 0.036), -0.022 + rng.uniform(0, 0.044)
    for index in range(count):
        traffic = index % 5 != 0
        when = WHEN + timedelta(minutes=index * 37) if traffic else None
        yield point(), point(), when, traffic


def test_routes_match_free_flow_bounds_and_oracle_bit_for_bit(grid):
    """Tighter bounds change which tiles are swept, never a route: v1 and v2 with traffic deltas and major groups,
    at several budgets, give the reference's routes (page-built free-flow bounds, no landmarks) bit for bit."""
    store, params = grid['store'], grid['params']
    reference = NativeTileRouter(store, params, pages=grid['plain'], cache_bytes=4_000_000)
    assert reference.prepared.landmarks == 0 and not reference.prepared.bounds_traffic
    routers = [NativeTileRouter(store, params, pages=grid['v1'], cache_bytes=b) for b in (60_000, 4_000_000)]
    routers += [NativeTileRouter(store, params, pages=grid['v2'], cache_bytes=b) for b in (60_000, 4_000_000)]
    assert all(r.prepared.bounds_traffic for r in routers[1::2])
    compared = 0
    swept = [0, 0]
    for origin, destination, when, traffic in _queries(random.Random(11), 60):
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
        for router in routers:
            got = router.search(source, target, when, traffic=traffic)
            assert got.edges == want.edges
            assert (got.cost, got.distance_m, got.duration_s, got.start_frac, got.end_frac) == \
                (want.cost, want.distance_m, want.duration_s, want.start_frac, want.end_frac)
        swept[0] += want.tiles_touched
        swept[1] += routers[-1].search(source, target, when, traffic=traffic).tiles_touched
        compared += 1
    assert compared >= 25
    assert swept[1] <= swept[0]


def test_v2_bounds_equal_v1_and_workers_byte_identical(grid, tmp_path):
    """The compact sidecar's cores give the same bound graph as v1's (bytes), with 1 or 2 workers."""
    v1, v2 = grid['v1'], grid['v2']
    assert (v1 / 'bounds.bin').read_bytes() == (v2 / 'bounds.bin').read_bytes()
    assert (v1 / 'landmarks.bin').read_bytes() == (v2 / 'landmarks.bin').read_bytes()
    assert {k: v for k, v in grid['stats'].items() if k != 'bound_bytes_read'} == \
        {k: v for k, v in grid['v2_stats'].items() if k != 'bound_bytes_read'}
    again = tmp_path / 'again'
    shutil.copytree(v1, again)
    prepare_bounds(grid['store'], again, grid['params'], cell_deg=0.005, major_cell_deg=0.001, workers=3)
    assert (again / 'bounds.bin').read_bytes() == (v1 / 'bounds.bin').read_bytes()
    index = _read_index(grid['store'], again, grid['params'])
    assert index['bounds_grouping'] == dict(cell_deg=0.005, major_cell_deg=0.001, major_max_class=1, traffic=True,
                                            source='transit-core')


def test_major_groups_and_free_flow_option(grid, tmp_path):
    """Without `major_cell_deg` the grouping is the cell grouping of before; with it motorway and trunk ghosts never
    share a group with other classes. `traffic=False` writes no deltas, and its free-flow values are the same."""
    store, params = grid['store'], grid['params']
    for owner in range(store.n_tiles):
        tile = store.load(owner)
        from opennav.tiles.native_pages import _groups
        assert np.array_equal(bounds_prep.ghost_groups(tile, cell_deg=0.005), _groups(tile, False, 0.005))
        ids = bounds_prep.ghost_groups(tile, cell_deg=0.005, major_cell_deg=0.001)
        major = tile.c['ghost_cls'] <= bounds_prep.MAJOR_MAX_CLASS
        assert not set(ids[major].tolist()) & set(ids[~major].tolist())
    free = tmp_path / 'free'
    shutil.copytree(grid['v1'], free)
    prepare_bounds(store, free, params, cell_deg=0.005, major_cell_deg=0.001, traffic=False)
    h_free, c_free = decode_tile((free / 'bounds.bin').read_bytes())
    h_tr, c_tr = decode_tile((grid['v1'] / 'bounds.bin').read_bytes())
    assert 'traffic' not in h_free and 'd1' not in c_free and h_tr['traffic']
    for key in ('owners', 'lookup', 'sizes', 'data', 'indices', 'indptr'):
        assert np.array_equal(c_free[key], c_tr[key])


def test_traffic_columns_fail_closed(grid, tmp_path):
    store, params = grid['store'], grid['params']
    bad = tmp_path / 'bad'
    shutil.copytree(grid['v1'], bad)
    header, cols = decode_tile((bad / 'bounds.bin').read_bytes())
    cols = dict(cols, d1=cols['d1'][:-1])
    blob = encode_tile(header, cols)
    (bad / 'bounds.bin').write_bytes(blob)
    index = _read_index(store, bad, params)
    index['bounds'] = [len(blob), sha256_bytes(blob)]
    index.pop('landmarks', None)
    (bad / 'landmarks.bin').unlink()
    _publish_index(bad, index)
    with pytest.raises(TileIntegrityError, match='traffic'):
        NativeTileRouter(store, params, pages=bad, cache_bytes=4_000_000)


def test_shared_thread_router_uses_the_traffic_bounds(grid):
    store, params = grid['store'], grid['params']
    owner = NativeTileRouter(store, params, pages=grid['v2'], cache_bytes=4_000_000)
    other = owner.thread_router() if hasattr(owner, 'thread_router') else None
    if other is None:
        pytest.skip('no thread routers')
    assert other.prepared.bounds_traffic and other.prepared.bounds_handle == owner.prepared.bounds_handle
    rng = random.Random(5)
    for origin, destination, when, traffic in _queries(rng, 10):
        try:
            a = owner.route(origin, destination, when, traffic=traffic)
        except SnapError:
            continue
        b = other.route(origin, destination, when, traffic=traffic)
        assert replace(a, states=0) == replace(b, states=0)
