"""Snapping over a tile package must be the oracle's `Router.snap`, with no monolith at query time.

The oracle is not "nearest edge": it is the owners of the 64 nearest densified vertices, walked in global edge
order with a 0.05 m hysteresis (opennav/tiles/snap.py). Global edge order is not stored in tiles, so exact
agreement needs the optional `snap-order/` sidecar; without it the router orders by `edge_key` and must say
(`tie`) wherever that guess could matter."""
from __future__ import annotations

import random

import numpy as np
import pytest

from opennav.engine.graph import build_graph
from opennav.engine.profile import CostModel, Params
from opennav.engine.search import Router
from opennav.tiles import SnapError, TileIntegrityError, TileRouter, TileStore, build_tiles, edge_key
from opennav.tiles.snap import ORDER_INDEX, SnapOrder, densify, write_snap_order
from test_tiles import grid_rows, seg, write_parquet


def test_ordered_benchmark_rejects_independent_disagreements():
    from benchmarks.native_tiles_atlanta import parity_failed

    for field in ('end_to_end_mismatches', 'independent_endpoint_mismatches'):
        assert parity_failed({'snap_order_loaded': True, field: [0]})
        assert not parity_failed({'snap_order_loaded': False, field: [0]})
    for field in ('matched_snap_mismatches', 'replay_input_mismatches'):
        assert parity_failed({'snap_order_loaded': False, field: [0]})
    assert not parity_failed({'snap_order_loaded': True, 'end_to_end_mismatches': []})


def key_of(g, e):
    return edge_key(g.seg_ids[g.seg_idx[e]], int(g.piece_idx[e]), bool(g.forward[e]))


def package(tmp_path, rows, target=25, name="pkg"):
    g = build_graph(write_parquet(rows, tmp_path / f"{name}.parquet"), log=lambda *_: None)
    root = tmp_path / name
    build_tiles(g, root, params=Params(), tile_target_edges=target, log=lambda *_: None)
    return g, root


def same_snap(g, want, got):
    """Edges in the oracle's own order, with the oracle's fractions and distance."""
    assert [key_of(g, e) for e, _ in want.edges] == [r.key for r, _ in got.edges]
    for (_, wf), (_, gf) in zip(want.edges, got.edges):
        assert gf == pytest.approx(wf, abs=1e-9)
    assert got.dist_m == pytest.approx(want.dist_m, abs=1e-9)
    assert got.lat == pytest.approx(want.lat, abs=1e-12) and got.lon == pytest.approx(want.lon, abs=1e-12)


@pytest.fixture(scope="module")
def grid(tmp_path_factory):
    d = tmp_path_factory.mktemp("snapgrid")
    rows, _pt = grid_rows(random.Random(11))
    g, root = package(d, rows)
    write_snap_order(g, root)
    return dict(g=g, root=root, oracle=Router(g, CostModel(g, Params())), rows=rows)


def points(rng, g, n):
    """Random points, half of them within a few metres of a graph vertex (where ties live)."""
    out = []
    for _ in range(n):
        if rng.random() < 0.5:
            v = rng.randrange(g.n_nodes)
            out.append((float(g.node_lat[v]) + rng.uniform(-3e-5, 3e-5), float(g.node_lon[v]) + rng.uniform(-3e-5, 3e-5)))
        else:
            out.append((33.0 + rng.uniform(-0.002, 0.026), -0.018 + rng.uniform(-0.002, 0.034)))
    return out


# ----------------------------------------------------------------------------- the oracle's vertex set
def test_densified_vertices_are_the_oracles_bit_for_bit(grid):
    g, oracle = grid["g"], grid["oracle"]
    mine = np.concatenate([densify(g.edge_geom(e), float(g.length_m[e])) for e in range(g.n_edges)])
    assert np.array_equal(mine, oracle._snap_pts)


# ----------------------------------------------------------------------------- parity
def test_snap_matches_oracle_exactly_with_the_order_sidecar(grid):
    g, oracle = grid["g"], grid["oracle"]
    router = TileRouter(TileStore(grid["root"]), cache_bytes=3 * 25_000)
    assert router.snap_order is not None
    compared = both_fail = 0
    for pt in points(random.Random(5), g, 300):
        try:
            want = oracle.snap(*pt)
        except ValueError:
            with pytest.raises(SnapError):
                router.snap(*pt)
            both_fail += 1
            continue
        got = router.snap(*pt)
        assert not got.tie
        same_snap(g, want, got)
        compared += 1
    assert compared >= 250
    assert router.cache.stats["evictions"] > 0  # the bounded cache really was exercised
    assert router.cache.stats["peak_bytes"] <= router.cache.max_bytes + 2 * max(t["bytes"] for t in router.store.tiles)


def test_without_the_sidecar_every_unflagged_snap_still_matches(grid):
    g, oracle = grid["g"], grid["oracle"]
    router = TileRouter(TileStore(grid["root"]), snap_order=False)
    assert router.snap_order is None
    unflagged = flagged = 0
    for pt in points(random.Random(6), g, 300):
        try:
            want = oracle.snap(*pt)
        except ValueError:
            continue
        got = router.snap(*pt)
        if got.tie:
            flagged += 1
            continue
        # one piece within 0.05 m: the winner cannot depend on order, but edge order is only edge_key's
        assert sorted(key_of(g, e) for e, _ in want.edges) == sorted(r.key for r, _ in got.edges)
        assert got.dist_m == pytest.approx(want.dist_m, abs=1e-9)
        unflagged += 1
    assert unflagged >= 200


def test_cache_size_never_changes_a_snap(grid):
    store = TileStore(grid["root"])
    tiny, big = TileRouter(store, cache_bytes=0), TileRouter(store, cache_bytes=500_000_000)
    for pt in points(random.Random(7), grid["g"], 60):
        try:
            a = tiny.snap(*pt)
        except SnapError:
            with pytest.raises(SnapError):
                big.snap(*pt)
            continue
        assert a == big.snap(*pt)


# ----------------------------------------------------------------------------- the order is the whole story
def twin_rows(first, second):
    """Two parallel one-block roads 0.04 m apart (inside the 0.05 m hysteresis), listed in the given order."""
    dlat = 0.04 / 110540.0
    mk = {"TA": seg("TA", [(0.0, 33.0), (0.004, 33.0)], [("a0", 0), ("a1", 1)]),
          "TB": seg("TB", [(0.0, 33.0 + dlat), (0.004, 33.0 + dlat)], [("b0", 0), ("b1", 1)])}
    far = seg("PR", [(0.0, 33.02), (0.004, 33.02)], [("p0", 0), ("p1", 1)], cls="primary")  # urban() needs a major road
    return [mk[first], mk[second], far]


@pytest.mark.parametrize("order", [("TA", "TB"), ("TB", "TA")])
def test_build_order_decides_a_hysteresis_tie_only_the_sidecar_knows(tmp_path, order):
    g, root = package(tmp_path, twin_rows(*order), target=1000)
    oracle = Router(g, CostModel(g, Params()))
    pt = (33.0002, 0.002)  # ~22 m north of both: TA is 0.04 m *farther* than TB
    want = oracle.snap(*pt)
    assert g.seg_ids[g.seg_idx[want.edges[0][0]]] == order[0]  # first listed wins, not the nearer one
    blind = TileRouter(TileStore(root))
    assert blind.snap_order is None and blind.snap(*pt).tie  # honest: cannot know
    write_snap_order(g, root)
    informed = TileRouter(TileStore(root))
    got = informed.snap(*pt)
    assert not got.tie
    same_snap(g, want, got)


# ----------------------------------------------------------------------------- the 64-vertex rule
def test_nearest_64_vertices_all_on_a_motorway_is_the_oracles_failure(tmp_path):
    # a 9 km motorway (~370 vertices) passes 30 m from the query; the only drivable road is 1.3 km away
    rows = [seg("MW", [(0.0, 33.0), (0.09, 33.0)], [("m0", 0), ("m1", 1)], cls="motorway"),
            seg("RES", [(0.0, 33.012), (0.09, 33.012)], [("r0", 0), ("r1", 1)])]
    g, root = package(tmp_path, rows, target=1000)
    oracle = Router(g, CostModel(g, Params()))
    pt = (33.0003, 0.045)
    with pytest.raises(ValueError):
        oracle.snap(*pt)
    write_snap_order(g, root)
    with pytest.raises(SnapError):
        TileRouter(TileStore(root)).snap(*pt)
    legacy = TileRouter(TileStore(root), snap_mode="radius").snap(*pt)  # the earlier "any admissible edge" rule
    assert g.seg_ids[g.seg_idx[next(e for e in range(g.n_edges) if key_of(g, e) == legacy.edges[0][0].key)]] == "RES"
    assert TileRouter(TileStore(root)).snap(*pt, allow_highway=True).dist_m == pytest.approx(
        oracle.snap(*pt, allow_highway=True).dist_m)


def test_the_radius_cap_is_an_exclusion(grid):
    with pytest.raises(SnapError):
        TileRouter(TileStore(grid["root"]), r_max_m=2000.0).snap(34.5, 0.0)


# ----------------------------------------------------------------------------- the sidecar fails closed
def test_sidecar_is_optional_additive_and_verified(tmp_path):
    g, root = package(tmp_path, twin_rows("TA", "TB"), target=1000)
    store = TileStore(root, verify="full")
    before = store.manifest["manifest_hash"]
    with pytest.raises(TileIntegrityError):
        TileRouter(store, snap_order=True)  # asked for, not there
    write_snap_order(g, root)
    assert TileStore(root, verify="full").manifest["manifest_hash"] == before  # package untouched
    router = TileRouter(TileStore(root))
    assert isinstance(router.snap_order, SnapOrder)
    assert TileRouter(TileStore(root), snap_order=False).snap_order is None
    tile = root / "snap-order" / "00000.u32"
    good = tile.read_bytes()
    uncached = SnapOrder(store, max_bytes=len(good) - 1)
    assert uncached.ranks(0).tobytes() == good and uncached.bytes == 0
    tile.write_bytes(bytes([good[0] ^ 1]) + good[1:])
    with pytest.raises(TileIntegrityError):
        uncached.ranks(0)
    with pytest.raises(TileIntegrityError):
        TileRouter(TileStore(root)).snap(33.0002, 0.002)
    tile.write_bytes(good)
    (root / ORDER_INDEX).write_text((root / ORDER_INDEX).read_text().replace('"manifest_hash": "', '"manifest_hash": "0'))
    with pytest.raises(TileIntegrityError):
        TileRouter(TileStore(root))
