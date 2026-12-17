"""Small, offline versions of the tile gates (docs/national-tiles.md sections 11-12) so CI runs them:

* G4 shortcut validity: the prepared sidecar (pages, bounds, transit cores) fails closed on a wrong profile,
  a tampered tile, stale params, a changed time model or cost model, and a missing or forged key; every
  unpacked edge of every route is allowed for the profile (checked against the package and, independently,
  the monolithic car graph), with negative controls proving the checker can fail.
* P6 / G5 determinism: 1 vs 2 worker processes, cache sizes and trip order give bitwise-identical results.
* P8: a metro's stored traffic columns and ETAs are unchanged when a second, denser metro shares the
  package (per-metro columns); the whole-graph columns are shown to change (design R4).
* P2 harness: stratified cut crossings and the comparison rules used by `benchmarks/tile_gates.py`.

The Atlanta-scale runs are `benchmarks/tile_gates.py`; results are recorded in docs/tile-usage.md.
"""
from __future__ import annotations

import ctypes as ct
import json
import os
import random
import shutil
from datetime import datetime, timedelta

import numpy as np
import pytest

from benchmarks.tile_gates import (MonoChecker, classify, crossings, mono_index, near_cut, stratum,
                                   synthetic_metro)
from opennav.engine.graph import build_graph
from opennav.engine.profile import CostModel, Params
from opennav.engine.search import Router
from opennav.tiles import (SnapError, TileIntegrityError, TileMismatchError, TileRouter, TileStore, build_tiles,
                           edge_key)
from opennav.tiles.allowed import PathChecker
from opennav.tiles.batch import digest, route_trips
from opennav.tiles.build import manifest_hash
from opennav.tiles.metro import concat_graphs, metro_traffic_columns
from opennav.tiles.native_pages import QueryPages, prepare_pages
from opennav.tiles.router import EdgeRef
from test_tiles import WHEN, fx, grid_rows, near, oracle_route, write_parquet  # noqa: F401  (fx: fixture)


def native_available():
    from opennav.tiles.native import tile_library_path
    path = tile_library_path()
    try:
        return bool(os.environ.get("OPENNAV_TILE_LIBRARY")) or (
            path.is_file() and hasattr(ct.PyDLL(str(path)), "opennav_tiles_v2_begin_v1"))
    except OSError:
        return False


needs_native = pytest.mark.skipif(not native_available(), reason="build the native tiled library (native/tiles.md)")


@pytest.fixture(scope="module")
def grid(tmp_path_factory):
    d = tmp_path_factory.mktemp("gates")
    rows, _ = grid_rows(random.Random(23), nx=10, ny=8)
    pqt = write_parquet(rows, d / "grid.parquet")
    g = build_graph(pqt, log=lambda *_: None)
    params = Params()
    root = d / "pkg"
    build_tiles(g, root, params=params, tile_target_edges=25, log=lambda *_: None)
    return dict(dir=d, g=g, params=params, root=root, store=TileStore(root, verify="full"),
                oracle=Router(g, CostModel(g, params)))


def dep(when):
    return None if when is None else datetime.fromisoformat(when)


def grid_trips(n, seed=3):
    rng = random.Random(seed)
    pt = lambda: (33.0 + rng.uniform(0, 0.032), -0.02 + rng.uniform(0, 0.04))  # noqa: E731
    trips = []
    for i in range(n):
        when = None if i % 3 == 0 else (WHEN + timedelta(minutes=37 * i)).isoformat()
        trips.append((pt(), pt(), when, when is not None))
    return trips


# --------------------------------------------------------------------------- G4: validity key, fail closed
def copy_package(src, dst):
    shutil.copytree(src, dst)
    return dst


def rechain(root, edit):
    m = json.loads((root / "manifest.json").read_text())
    edit(m)
    m["manifest_hash"] = manifest_hash(m)
    (root / "manifest.json").write_text(json.dumps(m))


def test_sidecar_refuses_a_wrong_profile(fx, tmp_path):
    store, params = fx["store"], fx["params"]
    pages = tmp_path / "pages"
    prepare_pages(store, pages, params)
    QueryPages(store, pages, params, 10 ** 8)  # the right key opens
    with pytest.raises(TileMismatchError, match="profile"):
        QueryPages(store, pages, params, 10 ** 8, profile="hgv@1")  # car shortcuts queried as hgv
    with pytest.raises(TileMismatchError, match="profile"):
        TileRouter(store, params, profile="hgv@1")  # and the router itself refuses the car package
    # a package that claims another profile is refused by the car router, too
    other = copy_package(fx["out"], tmp_path / "hgv-pkg")
    rechain(other, lambda m: m.update(profile="hgv@1"))
    with pytest.raises(TileMismatchError, match="profile"):
        TileRouter(TileStore(other), params)


def test_sidecar_refuses_a_tampered_tile(fx, tmp_path):
    params = fx["params"]
    pkg = copy_package(fx["out"], tmp_path / "pkg")
    pages = tmp_path / "pages"
    prepare_pages(TileStore(pkg), pages, params)
    tile = pkg / "tiles" / "00001.otile"
    data = bytearray(tile.read_bytes())
    data[-9] ^= 1
    tile.write_bytes(bytes(data))
    # (a) the manifest still names the old hash: any read of the tile fails, and so does a full verify
    with pytest.raises(TileIntegrityError, match="SHA-256"):
        TileStore(pkg, verify="full")
    with pytest.raises(TileIntegrityError, match="SHA-256"):
        TileRouter(TileStore(pkg), params).route(near("A"), near("H"), WHEN)
    # (b) someone re-chains the manifest to the tampered bytes: the shortcuts were not built on that tile
    import hashlib
    rechain(pkg, lambda m: m["tiles"][1].update(sha256=hashlib.sha256(bytes(data)).hexdigest()))
    store = TileStore(pkg)
    with pytest.raises(TileMismatchError, match=r"tile_sha256.*stale tiles \[1\]"):
        QueryPages(store, pages, params, 10 ** 8)


def test_sidecar_refuses_stale_params_time_and_cost_model(fx, tmp_path, monkeypatch):
    store, params = fx["store"], fx["params"]
    pages = tmp_path / "pages"
    prepare_pages(store, pages, params)
    turn = Params(signal_delay_s=params.signal_delay_s + 1)
    with pytest.raises(TileMismatchError, match="mismatch: params_key;"):
        QueryPages(store, pages, turn, 10 ** 8)  # a turn parameter: params only, the time domain is the same
    stale = Params(**{**params.__dict__, "am_peak_hour": params.am_peak_hour + 0.5})
    with pytest.raises(TileMismatchError, match="mismatch: time_key, params_key"):
        QueryPages(store, pages, stale, 10 ** 8)  # the set of time points the shortcuts cover moved
    # weekend points are a scaled copy of weekday points: scaling them down stays inside the same hull, so the
    # time domain is unchanged, but the sidecar is still refused (params differ)
    stale = Params(**{**params.__dict__, "weekend_scale": params.weekend_scale * 0.5})
    with pytest.raises(TileMismatchError, match="mismatch: params_key;"):
        QueryPages(store, pages, stale, 10 ** 8)
    import opennav.tiles.native_pages as native_pages
    monkeypatch.setattr(native_pages, "_cost_model_hash", lambda: "edited-profile-py")
    with pytest.raises(TileMismatchError, match="mismatch: cost_model"):
        QueryPages(store, pages, params, 10 ** 8)


def test_sidecar_key_cannot_be_dropped_or_forged(fx, tmp_path):
    store, params = fx["store"], fx["params"]
    pages = tmp_path / "pages"
    prepare_pages(store, pages, params)
    path = pages / "index.json"
    index = json.loads(path.read_text())
    index["validity"]["profile"] = "hgv@1"   # edited without re-hashing: the index itself is invalid
    path.write_text(json.dumps(index))
    with pytest.raises(TileIntegrityError, match="index"):
        QueryPages(store, pages, params, 10 ** 8)
    index["manifest_hash"] = manifest_hash(index)  # re-hashed: now the key says hgv and is refused for car
    path.write_text(json.dumps(index))
    with pytest.raises(TileMismatchError, match="profile"):
        QueryPages(store, pages, params, 10 ** 8)
    del index["validity"]  # a sidecar from before validity keys
    index["manifest_hash"] = manifest_hash(index)
    path.write_text(json.dumps(index))
    with pytest.raises(TileMismatchError, match="missing"):
        QueryPages(store, pages, params, 10 ** 8)


# --------------------------------------------------------------------------- G4: unpacked edges are allowed
def test_every_unpacked_edge_is_allowed_and_the_checker_can_fail(grid):
    g, store, params = grid["g"], grid["store"], grid["params"]
    router = TileRouter(store, params, cache_bytes=10 ** 8)
    checker = PathChecker(store)
    sorted_keys, arcs, _ = mono_index(g)
    mono = MonoChecker(sorted_keys, arcs)
    routes = failed = 0
    sample = None
    for o, d, when, traffic in grid_trips(60):
        try:
            r = router.route(o, d, dep(when), traffic)
        except SnapError:
            failed += 1
            continue
        routes += 1
        assert checker.violations(r.edges) == []
        assert mono.violations([e.key for e in r.edges]) == 0
        if len(r.edges) >= 3 and sample is None:
            sample = r
    assert routes >= 40 and sample is not None, (routes, failed)
    # negative controls: a skipped edge (no such turn), a reversed edge, a key that is not stored
    e = sample.edges
    assert checker.violations([e[0], e[2]]) and mono.violations([e[0].key, e[2].key]) == 1
    with checker.cache.acquire(e[1].tile) as tile:
        rev = (int(tile.c["rev_tile"][e[1].local]), int(tile.c["rev_local"][e[1].local]), int(tile.c["rev_key"][e[1].local]))
    if rev[2]:
        assert checker.violations([e[0], EdgeRef(*rev)])  # u-turn onto the opposite direction mid-path
    assert checker.violations([EdgeRef(e[0].tile, e[0].local, e[0].key ^ 1)])
    assert mono.violations([e[0].key ^ 1]) == 1


def test_profile_denied_and_banned_moves_are_violations(fx):
    """Fixture: the car-denied HGV crossing is stored only as an x-edge; banned turns and the one-way are absent."""
    store, g = fx["store"], fx["g"]
    checker = PathChecker(store)
    xs = [(t, x) for t in range(store.n_tiles) for x in store.load(t).x_edges()]
    assert xs
    t, x = xs[0]
    assert any("x-edge" in v or "not stored" in v for v in checker.violations([EdgeRef(t, 0, x["edge_key"])]))

    def ref(seg_id, forward):  # the piece that starts at the segment's first connector
        assert any(g.seg_ids[g.seg_idx[e]] == seg_id and g.piece_idx[e] == 0 for e in range(g.n_edges))
        k = edge_key(seg_id, 0, forward)
        for tid in range(store.n_tiles):
            hit = np.nonzero(store.load(tid).c["edge_key"] == np.uint64(k))[0]
            if len(hit):
                return EdgeRef(tid, int(hit[0]), k)
    assert checker.violations([ref("AB", True), ref("BC", True)])   # TURN-1, from west onto the crossing
    assert checker.violations([ref("FG", True), ref("GH", True)])   # TURN-2, from the crossing (a ghost)
    assert checker.violations([ref("BC", True), ref("CD", True)])   # TURN-3, vehicle-conditioned (car too)
    assert checker.violations([ref("AB", True), ref("BF", True)]) == []  # an allowed turn at B passes


@needs_native
def test_native_shortcut_routes_unpack_to_allowed_edges(grid, tmp_path):
    from opennav.tiles.native import NativeTileRouter
    store, params, g = grid["store"], grid["params"], grid["g"]
    pages = tmp_path / "pages"
    stats = prepare_pages(store, pages, params, fine_bounds=True, snap_index=True, transit_core=True)
    router = NativeTileRouter(store, params, pages=pages, cache_bytes=200_000)
    checker = PathChecker(store)
    mono = MonoChecker(*mono_index(g)[:2])
    routes = 0
    for o, d, when, traffic in grid_trips(120, seed=9):
        try:
            r = router.route(o, d, dep(when), traffic)
        except SnapError:
            continue
        routes += 1
        assert checker.violations(r.edges) == [] and mono.violations([e.key for e in r.edges]) == 0
    assert routes >= 80 and stats.get("transit_tiles", 0) > 0 and router.prepared.transit_reads > 0


# --------------------------------------------------------------------------- P6 / G5: bitwise determinism
def test_one_vs_two_workers_cache_and_order_are_bitwise_identical(grid):
    trips = grid_trips(40, seed=4)
    biggest = max(t["bytes"] for t in grid["store"].tiles)
    base = route_trips(grid["root"], trips, native=False, workers=1, cache_bytes=10 ** 9, chunk=7)
    assert sum(r["status"] == "ok" for r in base) >= 25
    runs = [route_trips(grid["root"], trips, native=False, workers=2, cache_bytes=10 ** 9, chunk=7),
            route_trips(grid["root"], trips, native=False, workers=1, cache_bytes=0, chunk=7),
            route_trips(grid["root"], trips, native=False, workers=1, cache_bytes=biggest, order="random", seed=8),
            route_trips(grid["root"], trips, native=False, workers=2, cache_bytes=biggest, order="input", chunk=3)]
    assert all(digest(r) == digest(base) for r in runs)
    assert all(r == base for r in runs)  # same statuses, keys and float bits, in input order


@needs_native
def test_native_one_vs_two_workers_are_bitwise_identical(grid, tmp_path):
    pages = tmp_path / "pages"
    prepare_pages(grid["store"], pages, grid["params"], fine_bounds=True, snap_index=True, transit_core=True)
    trips = grid_trips(60, seed=5)
    params = grid["params"]
    base = route_trips(grid["root"], trips, pages=pages, params=params, workers=1, cache_bytes=4_000_000, chunk=9)
    assert sum(r["status"] == "ok" for r in base) >= 35
    for kw in (dict(workers=2), dict(workers=1, cache_bytes=0), dict(workers=1, order="random", seed=3)):
        run = route_trips(grid["root"], trips, pages=pages, params=params,
                          **{"cache_bytes": 4_000_000, "chunk": 9, **kw})
        assert digest(run) == digest(base)


# --------------------------------------------------------------------------- P8: a second metro
@pytest.fixture(scope="module")
def two_metros(tmp_path_factory, grid):
    d = tmp_path_factory.mktemp("p8")
    import pyarrow as pa
    import pyarrow.parquet as pq
    pqt = d / "syn.parquet"
    pq.write_table(pa.Table.from_pylist(synthetic_metro(lat0=34.2, lon0=0.5, n=24, step_m=90.0)), pqt)
    syn = build_graph(pqt, log=lambda *_: None)
    a = grid["g"]
    both = concat_graphs(a, syn)
    box = lambda h: (float(h.node_lon.min()), float(h.node_lat.min()),  # noqa: E731
                     float(h.node_lon.max()), float(h.node_lat.max()))
    metros = [("a", box(a)), ("b", box(syn))]
    params = grid["params"]
    out = {}
    for name, graph, kw in (("alone", a, dict(metros=[("a", box(a))])), ("per-metro", both, dict(metros=metros)),
                            ("whole-graph", both, {})):
        root = d / name
        build_tiles(graph, root, params=params, tile_target_edges=25, log=lambda *_: None, **kw)
        out[name] = TileStore(root)
    return dict(out, both=both, metros=metros, syn=syn)


def columns_by_key(store):
    got = {}
    for t in range(store.n_tiles):
        c = store.load(t).c
        for i, k in enumerate(c["edge_key"].tolist()):
            got[k] = (c["urban"][i].tobytes(), c["inbound"][i].tobytes(), c["dist_core_km"][i].tobytes())
    return got


def test_per_metro_columns_reproduce_a_single_metro_build(grid, two_metros):
    # one metro given explicitly == the whole-graph build, byte for byte (only the manifest records the scope)
    alone = [t["sha256"] for t in two_metros["alone"].tiles]
    assert alone == [t["sha256"] for t in grid["store"].tiles]
    assert two_metros["alone"].manifest["traffic_scope"]["mode"] == "per-metro"
    assert "traffic_scope" not in grid["store"].manifest
    ref = columns_by_key(grid["store"])
    per = columns_by_key(two_metros["per-metro"])
    whole = columns_by_key(two_metros["whole-graph"])
    assert all(per[k] == v for k, v in ref.items())          # P8: metro A's stored inputs unchanged
    assert sum(whole[k] != v for k, v in ref.items()) > 0.5 * len(ref)  # R4: whole-graph columns move
    _, _, _, rep = metro_traffic_columns(two_metros["both"], grid["params"], two_metros["metros"])
    assert rep["a"]["edges"] == grid["g"].n_edges and rep["b"]["edges"] == two_metros["syn"].n_edges
    assert "rest" not in rep


def test_second_metro_leaves_first_metro_etas_unchanged(grid, two_metros):
    params = grid["params"]
    alone = TileRouter(grid["store"], params, cache_bytes=10 ** 8)
    per = TileRouter(two_metros["per-metro"], params, cache_bytes=10 ** 8)
    whole = TileRouter(two_metros["whole-graph"], params, cache_bytes=10 ** 8)

    def index(store):
        return {k: (t, i) for t in range(store.n_tiles) for i, k in enumerate(store.load(t).c["edge_key"].tolist())}

    where = {"per": index(per.store), "whole": index(whole.store)}
    from opennav.tiles.router import TileSnap
    compared = differ_whole = 0
    for o, d, when, traffic in grid_trips(40, seed=6):
        if not traffic:
            continue  # free flow never reads the traffic columns
        try:
            src, dst = alone.snap(*o), alone.snap(*d)
            want = alone.search(src, dst, WHEN + timedelta(minutes=compared * 41), True)
        except SnapError:
            continue
        for name, router in (("per", per), ("whole", whole)):
            s2, d2 = (TileSnap(s.lat, s.lon, s.dist_m, [(EdgeRef(*where[name][e.key], e.key), f) for e, f in s.edges])
                      for s in (src, dst))
            got = router.search(s2, d2, WHEN + timedelta(minutes=compared * 41), True)
            same = ([e.key for e in got.edges], got.duration_s, got.distance_m, got.cost) == \
                ([e.key for e in want.edges], want.duration_s, want.distance_m, want.cost)
            if name == "per":
                assert same  # bitwise: path, ETA, distance and cost
            else:
                differ_whole += not same
        compared += 1
    assert compared >= 15 and differ_whole > 0


# --------------------------------------------------------------------------- P2-P4 harness on the grid
def test_stratified_cut_crossings_and_comparison_rules(grid):
    store, g, params = grid["store"], grid["g"], grid["params"]
    router = TileRouter(store, params, cache_bytes=10 ** 8)
    seen = {}
    for o, d, when, traffic in grid_trips(80, seed=12):
        try:
            got = router.route(o, d, dep(when), traffic)
        except SnapError:
            continue
        seen[stratum(crossings(got.edges))] = seen.get(stratum(crossings(got.edges)), 0) + 1
        want = oracle_route(dict(g=g, oracle=grid["oracle"]), o, d, dep(when), traffic)
        from benchmarks.tile_gates import path_hash
        t = dict(status="ok", path=path_hash([e.key for e in got.edges]), cost=got.cost, distance_m=got.distance_m,
                 duration_s=got.duration_s)
        w = dict(status="ok", path=path_hash(want["keys"]), cost=want["cost"], distance_m=want["dist"],
                 duration_s=want["dur"])
        assert classify(t, w) == "match"
    assert set(seen) == {"0", "1", "2", "3+"}, seen
    # the rules themselves
    ok = dict(status="ok", path="p", cost=10.0, distance_m=100.0, duration_s=12.0)
    assert classify(dict(ok, cost=10.0005), ok) == "match"
    assert classify(dict(ok, path="q", cost=10.0005, duration_s=12.0007), ok) == "equal-cost-alternative"
    assert classify(dict(ok, path="q", cost=10.01), ok) == "path-mismatch"
    assert classify(dict(ok, duration_s=12.1), ok) == "metric-mismatch"
    assert classify(dict(status="unreachable"), ok) == "outcome-mismatch"
    # near_cut never claims a point near a cut unless another tile is provably within the distance
    rng = random.Random(1)
    for _ in range(200):
        lat, lon = 33.0 + rng.uniform(0, 0.03), -0.02 + rng.uniform(0, 0.04)
        if near_cut(store, lat, lon, 30.0):
            assert any(store.tile_of_point(lat + dy, lon + dx) != store.tile_of_point(lat, lon)
                       for dy in np.linspace(-0.0003, 0.0003, 13) for dx in np.linspace(-0.0004, 0.0004, 13))

