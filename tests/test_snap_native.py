"""WP3: the snap oracle in Rust (`native/src/snap.rs`) over `snap.bin` v2 must be the Python reference, bit for
bit: the densified vertices (`snap.densify`: np.hypot / np.cumsum / np.linspace / np.interp), the projection
(`router._project`, both code paths), the box lower bounds, and whole snaps (edges, fractions, distance, point,
tie flag), with and without the snap-order sidecar. v1 sidecars must still read."""
from __future__ import annotations

import ctypes as ct
import hashlib
import json
import os
import random
import threading

import numpy as np
import pytest

from opennav.engine.graph import build_graph
from opennav.engine.profile import CostModel, Params
from opennav.engine.search import Router
from opennav.tiles import SnapError, TileIntegrityError, TileRouter, TileStore, build_tiles
from opennav.tiles.build import manifest_hash
from opennav.tiles.native import NativeTileRouter, tile_library_path
from opennav.tiles.native_pages import prepare_pages
from opennav.tiles.router import _project
from opennav.tiles.snap import box_distances, densify, write_snap_order
from opennav.tiles import snap_pages as sp
from test_tile_snap import points, same_snap, seg, twin_rows
from test_tiles import grid_rows, write_parquet


@pytest.fixture(scope='module')
def lib():
    path = tile_library_path()
    if not os.environ.get('OPENNAV_TILE_LIBRARY') and (
            not path.is_file() or not hasattr(ct.CDLL(str(path)), 'opennav_snap_v2_open')):
        pytest.skip('build native tiled release library first (native/tiles.md)')
    return sp.snap_library(path)


def bits(a):
    return np.ascontiguousarray(a, dtype=np.float64).view(np.uint64)


# ----------------------------------------------------------------------------- arithmetic, bit for bit
def random_edges(seed, n):
    """Random, curved, sparse (densified), duplicate-point, all-equal and threshold-length polylines."""
    rng = np.random.default_rng(seed)
    out = []
    for i in range(n):
        m = int(rng.integers(2, 40 if i % 11 == 0 else 9))
        kind = i % 6
        if kind == 0:   # straight
            geo = np.linspace(0, 1, m)[:, None] * rng.normal(size=2) * 1e-3
        elif kind == 1:  # curved
            ang = np.cumsum(rng.uniform(-0.8, 0.8, size=m))
            geo = np.cumsum(np.c_[np.cos(ang), np.sin(ang)] * 10 ** rng.uniform(-5.5, -3), axis=0)
        else:           # random walk at random scales
            geo = np.cumsum(rng.normal(size=(m, 2)) * 10 ** rng.uniform(-7, -2), axis=0)
        geo = geo + [rng.uniform(25, 49), rng.uniform(-124, -67)]
        if kind == 3 and m > 2:
            j = int(rng.integers(1, m))
            geo[j] = geo[j - 1]   # repeated vertex: zero-length step, equal xp in np.interp
        if kind == 4 and i % 4 == 0:
            geo[:] = geo[0]       # degenerate: all points equal
        length = [float(rng.uniform(0, 5000)), 50.0 * (m - 1), np.nextafter(50.0 * (m - 1), np.inf),
                  float(rng.uniform(0, 60)), 25.0 * int(rng.integers(2, 200)), float(rng.uniform(0, 200))][kind]
        out.append((geo, length))
    return out


def test_densify_is_bit_identical(lib):
    library, fma = lib
    compared = densified = 0
    for geo, length in random_edges(1, 6000):
        want = densify(geo, length)
        got = sp.native_densify(library, geo, length, fma)
        assert np.array_equal(bits(want), bits(got)), (geo.tolist(), length)
        compared += 1
        densified += len(want) != len(geo)
    assert compared == 6000 and densified > 2000


def test_densify_on_every_edge_of_a_real_graph(lib, tmp_path):
    library, fma = lib
    rows, _ = grid_rows(random.Random(11))
    g = build_graph(write_parquet(rows, tmp_path / 'g.parquet'), log=lambda *_: None)
    oracle = Router(g, CostModel(g, Params()))
    mine = np.concatenate([sp.native_densify(library, g.edge_geom(e), float(g.length_m[e]), fma)
                           for e in range(g.n_edges)])
    assert np.array_equal(bits(mine), bits(oracle._snap_pts))


def test_projection_and_box_distance_are_bit_identical(lib):
    library, _ = lib
    rng = np.random.default_rng(3)
    for geo, _len in random_edges(2, 3000):
        k = (110540.0, 111320.0 * np.cos(np.radians(float(rng.uniform(25, 49)))))
        q = np.array([geo[0, 0] * k[0], geo[0, 1] * k[1]]) + rng.normal(size=2) * 10 ** rng.uniform(-2, 3)
        for at in (None, q + rng.normal(size=2), np.array([geo[1, 0] * k[0], geo[1, 1] * k[1]])):
            d, frac, p = _project(geo, q, k, at=at)
            nd, nfrac, np_ = sp.native_project(library, geo, q, k, at)
            assert (bits([d, frac]) == bits([nd, nfrac])).all() and (bits(p) == bits(np_)).all()
        box = np.array([[geo[:, 0].min(), geo[:, 0].max(), geo[:, 1].min(), geo[:, 1].max()]])
        want = box_distances(box, q, k)[0]
        got = library.opennav_snap_v2_box_distance(box.ctypes.data, float(q[0]), float(q[1]), float(k[0]), float(k[1]))
        assert bits([want]) == bits([got])
    # hypot itself (box at a point, query at the origin, unit scale): the libm both sides call
    for x, y in rng.normal(size=(20000, 2)) * 10 ** rng.uniform(-8, 8, size=(20000, 2)):
        box = np.array([x, x, y, y])
        assert bits([np.hypot(abs(x), abs(y))]) == bits([library.opennav_snap_v2_box_distance(
            box.ctypes.data, 0.0, 0.0, 1.0, 1.0)])


def test_sha256_matches_hashlib(lib):
    library, _ = lib
    rng = np.random.default_rng(4)
    for n in [0, 1, 55, 56, 63, 64, 65, 119, 120, 127, 128, 1000, 65537]:
        data = rng.integers(0, 256, size=n, dtype=np.uint8).tobytes()
        out = ct.create_string_buffer(32)
        library.opennav_snap_v2_sha256(data, n, out)
        assert out.raw == hashlib.sha256(data).digest()


# ----------------------------------------------------------------------------- whole snaps
def package(tmp_path, rows, target, name='pkg', order=True):
    g = build_graph(write_parquet(rows, tmp_path / f'{name}.parquet'), log=lambda *_: None)
    root = tmp_path / name
    build_tiles(g, root, params=Params(), tile_target_edges=target, log=lambda *_: None)
    pages = tmp_path / f'{name}-pages'
    prepare_pages(TileStore(root), pages, Params(), snap_index=True)
    if order:
        write_snap_order(g, root)
    return g, root, pages


@pytest.fixture(scope='module')
def grid(tmp_path_factory, lib):
    d = tmp_path_factory.mktemp('snapv2')
    g, root, pages = package(d, grid_rows(random.Random(11))[0], target=40)
    return dict(g=g, root=root, pages=pages, oracle=Router(g, CostModel(g, Params())))


def snap_or_none(router, pt, **kw):
    try:
        return router.snap(*pt, **kw)
    except SnapError:
        return None


@pytest.mark.parametrize('order', [True, False])
def test_v2_snaps_equal_the_python_reference(grid, order):
    store = TileStore(grid['root'])
    reference = TileRouter(store, snap_order=order)
    native = NativeTileRouter(store, Params(), pages=grid['pages'], cache_bytes=2_000_000, snap_order=order)
    assert native.snap_pages.native and (native.snap_order is not None) == order
    n = ties = 0
    rng = random.Random(21 if order else 22)
    pts = points(rng, grid['g'], 400) + [(33.0 + rng.uniform(-0.01, 0.04), -0.018 + rng.uniform(-0.01, 0.05))
                                         for _ in range(100)]
    for pt in pts:
        for allow in (False, True):
            want, got = snap_or_none(reference, pt, allow_highway=allow), snap_or_none(native, pt, allow_highway=allow)
            assert got == want  # dataclass equality: every float exactly, edges in order, tie, piece
            n += want is not None
            ties += bool(want and want.tie)
            if want is not None and order and not want.tie and not allow:
                same_snap(grid['g'], grid['oracle'].snap(*pt), got)
    assert n >= 900 and (order or ties > 0)


def test_v2_dedups_pieces_and_drops_densified_vertices(grid):
    store = TileStore(grid['root'])
    edges = pieces = groups = 0
    for t in range(store.n_tiles):
        tile = store.load(t)
        base, members, member_off, member_rev = sp._geometry_groups(tile)
        groups += len(base)
        edges += tile.n_edges
        pieces += len(set(tile.c['piece_key'].tolist()))
        assert sorted(members.tolist()) == list(range(tile.n_edges))
        for g, b in enumerate(base.tolist()):
            line = tile.edge_geom(b)
            for e, rev in zip(members[member_off[g]:member_off[g + 1]].tolist(),
                              member_rev[member_off[g]:member_off[g + 1]].tolist()):
                assert tile.c['piece_key'][e] == tile.c['piece_key'][b]
                assert bits([tile.c['length_m'][e]]) == bits([tile.c['length_m'][b]])
                assert np.array_equal(bits(line[::-1] if rev else line), bits(tile.edge_geom(e)))
    assert groups == pieces < edges  # two-way pieces are stored once
    index = json.loads((grid['pages'] / 'index.json').read_text())
    assert sp.INDEX_KEY in index and sp.INDEX_KEY_V1 not in index


def as_v1(store, pages, out):
    """A v1 sidecar of the same package: v1 snap blocks, the index re-keyed and re-hashed."""
    import shutil
    out.mkdir()
    for name in ('pages.bin', 'bounds.bin', 'landmarks.bin', 'components.bin', 'transit.bin'):
        if (pages / name).exists():
            shutil.copy(pages / name, out / name)
    index = json.loads((pages / 'index.json').read_text())
    del index[sp.INDEX_KEY]
    with (out / 'snap.bin').open('xb') as stream:
        index[sp.INDEX_KEY_V1] = [sp.write_snap_parts_v1(t, *sp.snap_page_parts_v1(store.load(t)), stream)
                                  for t in range(store.n_tiles)]
    index['manifest_hash'] = manifest_hash(index)
    (out / 'index.json').write_text(json.dumps(index, sort_keys=True))
    return out


def test_v1_sidecars_still_read(grid, tmp_path):
    store = TileStore(grid['root'])
    v1 = NativeTileRouter(store, Params(), pages=as_v1(store, grid['pages'], tmp_path / 'v1'), snap_order=True)
    v2 = NativeTileRouter(store, Params(), pages=grid['pages'], snap_order=True)
    assert not v1.snap_pages.native and v2.snap_pages.native
    for pt in points(random.Random(23), grid['g'], 80):
        assert snap_or_none(v1, pt) == snap_or_none(v2, pt)
    assert (tmp_path / 'v1' / 'snap.bin').stat().st_size > (grid['pages'] / 'snap.bin').stat().st_size


def test_lru_is_capped_and_the_rest_goes_to_pages(grid):
    store = TileStore(grid['root'])
    big = NativeTileRouter(store, Params(), pages=grid['pages'], cache_bytes=4_000_000_000)
    raw = min(4_000_000_000 // 4, max(t['bytes'] for t in store.tiles) * 3)
    assert big.snap_pages.budget == min(raw, sp.SNAP_CACHE_MAX_BYTES)
    plain = NativeTileRouter(store, Params(), pages=grid['pages'], cache_bytes=4_000_000_000, snap_mode='radius')
    assert big.page_budget == plain.page_budget + raw - big.snap_pages.budget


def test_threads_share_nothing_and_agree(grid):
    store = TileStore(grid['root'])
    router = NativeTileRouter(store, Params(), pages=grid['pages'], cache_bytes=200_000)
    pts = points(random.Random(24), grid['g'], 120)
    want = [snap_or_none(router, p) for p in pts]
    got = [None] * 2

    def run(i):
        got[i] = [snap_or_none(router, p) for p in pts]

    threads = [threading.Thread(target=run, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert got[0] == want and got[1] == want


def test_equal_distance_ties_at_the_64th_vertex(tmp_path, lib):
    # 90 identical roads: hundreds of vertices at exactly the K-th distance (the explicit tie rule)
    rows = [seg(f'road{i}', [(0., 33.), (0.004, 33.)], [(f'a{i}', 0), (f'b{i}', 1)], cls='primary') for i in range(90)]
    g, root, pages = package(tmp_path, rows, target=1000)
    store = TileStore(root)
    for order in (True, False):
        want = TileRouter(store, snap_order=order).snap(33., 0.)
        assert NativeTileRouter(store, Params(), pages=pages, cache_bytes=0, snap_order=order).snap(33., 0.) == want


def test_corrupt_or_foreign_blocks_fail_closed(tmp_path, lib):
    g, root, pages = package(tmp_path, twin_rows('TA', 'TB'), target=1000)
    store = TileStore(root)
    router = NativeTileRouter(store, Params(), pages=pages, cache_bytes=0)
    good = router.snap(33.0002, 0.002)
    path = pages / 'snap.bin'
    original = path.read_bytes()
    for offset in (0, 9, router.snap_pages.entries[0][0], len(original) - 1):
        with path.open('r+b') as stream:
            stream.seek(offset)
            stream.write(bytes([original[offset] ^ 1]))
        with pytest.raises(TileIntegrityError, match='SHA-256'):
            router.snap(33.0002, 0.002)
        path.write_bytes(original)
    assert router.snap(33.0002, 0.002) == good
    path.write_bytes(original + b'\0')
    with pytest.raises(TileIntegrityError, match='size'):
        NativeTileRouter(store, Params(), pages=pages)
