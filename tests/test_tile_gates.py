"""Small, offline versions of the tile gates (docs/national-tiles.md sections 11-12) so CI runs them:

* G4 shortcut validity: the prepared sidecar (pages, bounds, transit cores) fails closed on a wrong profile,
  a tampered tile, stale params, a changed time model or cost model, and a missing or forged key; every
  unpacked edge of every route is allowed for the profile (checked against the package and, independently,
  the monolithic car graph), with negative controls proving the checker can fail.
* P6 / G5 determinism: 1 vs 2 worker processes, cache sizes and trip order give bitwise-identical results.
* P8: a metro's stored traffic columns and ETAs are unchanged when a second, denser metro shares the
  package (national@1, one anchor per metro); the single global model is shown to change them (design R4).
* P2 harness: stratified cut crossings and the comparison rules used by `benchmarks/tile_gates.py`.

The Atlanta-scale runs are `benchmarks/tile_gates.py`; results are recorded in docs/tile-gates.md.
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
    for kw in (dict(workers=2), dict(workers=1, cache_bytes=0), dict(workers=1, order="random", seed=3),
               dict(workers=2, worker_mode="threads"), dict(workers=3, worker_mode="threads", order="input"),
               dict(workers=2, worker_mode="threads", cache_bytes=300_000, chunk=2)):   # evicting shared cache
        run = route_trips(grid["root"], trips, pages=pages, params=params,
                          **{"cache_bytes": 4_000_000, "chunk": 9, **kw})
        assert digest(run) == digest(base), kw
    with pytest.raises(ValueError):
        route_trips(grid["root"], trips, native=False, workers=2, worker_mode="threads")


# --------------------------------------------------------------------------- P8: a second metro
A_BOX = (-0.03, 32.99, 0.03, 33.04)       # the grid fixture
B_BOX = (0.49, 34.19, 0.53, 34.22)        # synthetic_metro(lat0=34.2, lon0=0.5, n=24, step_m=90)


@pytest.fixture(scope="module")
def two_metros(tmp_path_factory, grid):
    """national@1 (docs/tile-usage.md): metro A alone, A plus a denser metro B with an anchor each, and A plus B
    under the single global traffic model, for contrast."""
    from opennav.tiles.stream import build_tiles_streaming
    d = tmp_path_factory.mktemp("p8")
    a = grid["dir"] / "grid.parquet"
    b = write_parquet(synthetic_metro(lat0=34.2, lon0=0.5, n=24, step_m=90.0), d / "syn.parquet")
    out = {}
    for name, files, kw in (("alone", a, dict(national=True, anchors=[("a", A_BOX)])),
                            ("both", [b, a], dict(national=True, anchors=[("b", B_BOX), ("a", A_BOX)])),
                            ("global", [b, a], dict(order="canonical"))):
        build_tiles_streaming(files, d / name, params=grid["params"], tile_target_edges=25, workers=1,
                              log=lambda *_: None, **kw)
        out[name] = TileStore(d / name, verify="full")
    return out


def columns_by_key(store):
    got = {}
    for t in range(store.n_tiles):
        c = store.load(t).c
        for i, k in enumerate(c["edge_key"].tolist()):
            got[k] = (c["urban"][i].tobytes(), c["inbound"][i].tobytes(), c["dist_core_km"][i].tobytes())
    return got


def test_second_metro_leaves_first_metro_columns_unchanged(two_metros):
    ref = columns_by_key(two_metros["alone"])
    both, glob = columns_by_key(two_metros["both"]), columns_by_key(two_metros["global"])
    assert set(ref) < set(both)
    assert all(both[k] == v for k, v in ref.items())                       # P8: bit-identical by key
    assert sum(glob[k] != v for k, v in ref.items()) > 0.5 * len(ref)      # R4: one normaliser moves them
    zero = np.float64(0).tobytes()
    assert any(v[0] != zero for k, v in both.items() if k not in ref)      # B has its own traffic model


def test_second_metro_leaves_first_metro_etas_unchanged(grid, two_metros):
    """Same path, ETA, distance and cost to the bit on A's trips, snapped in A alone and moved by edge key
    (the Morton cuts differ); the global model changes some."""
    from opennav.tiles.router import TileSnap
    params = grid["params"]
    alone = TileRouter(two_metros["alone"], params, cache_bytes=10 ** 8)
    others = {n: TileRouter(two_metros[n], params, cache_bytes=10 ** 8) for n in ("both", "global")}

    def index(store):
        return {k: (t, i) for t in range(store.n_tiles) for i, k in enumerate(store.load(t).c["edge_key"].tolist())}

    where = {n: index(r.store) for n, r in others.items()}
    compared = differ_global = 0
    for o, d, when, traffic in grid_trips(40, seed=6):
        if not traffic:
            continue  # free flow never reads the traffic columns
        try:
            src, dst = alone.snap(*o), alone.snap(*d)
            want = alone.search(src, dst, WHEN + timedelta(minutes=compared * 41), True)
        except SnapError:
            continue
        for name, router in others.items():
            s2, d2 = (TileSnap(s.lat, s.lon, s.dist_m, [(EdgeRef(*where[name][e.key], e.key), f) for e, f in s.edges])
                      for s in (src, dst))
            got = router.search(s2, d2, WHEN + timedelta(minutes=compared * 41), True)
            same = ([e.key for e in got.edges], got.duration_s, got.distance_m, got.cost) == \
                ([e.key for e in want.edges], want.duration_s, want.distance_m, want.cost)
            if name == "both":
                assert same  # bitwise: path, ETA, distance and cost
            else:
                differ_global += not same
        compared += 1
    assert compared >= 15 and differ_global > 0


# --------------------------------------------------------------------------- P2-P4 harness on the grid
def test_r5_independent_snaps_and_etas_are_unchanged_by_a_second_metro(grid, two_metros):
    """Design R5: each package snaps A's points with A's own projection latitude (its anchor's lat0), so the
    snaps and the routes of A's trips are bit-identical with or without metro B, snapped independently; and
    equal to the monolithic oracle's snaps. The global package projects at the median of A and B (contrast)."""
    from benchmarks.tile_gates import snap_sig
    params = grid["params"]
    routers = {n: TileRouter(two_metros[n], params, cache_bytes=10 ** 8) for n in ("alone", "both", "global")}
    g, oracle = grid["g"], grid["oracle"]
    keys = [edge_key(g.seg_ids[g.seg_idx[e]], int(g.piece_idx[e]), bool(g.forward[e])) for e in range(g.n_edges)]
    assert routers["alone"].store.proj_lat0_at(33.01, 0.0) == routers["both"].store.proj_lat0_at(33.01, 0.0) \
        == float(np.median(g.node_lat)) != routers["global"].store.proj_lat0_at(33.01, 0.0)
    compared = differ_global = untied = 0
    for i, (o, d, when, traffic) in enumerate(grid_trips(40, seed=6)):
        try:
            snaps = {n: (r.snap(*o), r.snap(*d)) for n, r in routers.items()}
        except SnapError:
            continue
        sig = {n: [snap_sig(s) for s in v] for n, v in snaps.items()}
        assert sig["alone"] == sig["both"]
        if not any(s.tie for s in snaps["alone"]):  # no snap-order sidecar here: ties are edge_key order
            assert sig["alone"] == [snap_sig(oracle.snap(*p), lambda e: keys[e]) for p in (o, d)]
            untied += 1
        differ_global += sig["global"] != sig["alone"]
        when = WHEN + timedelta(minutes=41 * i)
        a, b = (routers[n].search(*snaps[n], when, True) for n in ("alone", "both"))
        assert ([e.key for e in a.edges], a.duration_s, a.distance_m, a.cost) == \
            ([e.key for e in b.edges], b.duration_s, b.distance_m, b.cost)
        compared += 1
    assert compared >= 30 and untied >= 20 and differ_global > 0


def test_projection_latitude_rules(two_metros):
    """Inside an anchor: its lat0; outside every anchor: the home tile's proj_lat0; no per-area data: the
    package's proj_lat0."""
    both, glob = two_metros["both"], two_metros["global"]
    lat0 = {d["name"]: d["lat0"] for d in both.manifest["traffic_domains"]}
    assert both.proj_rule == "anchor-or-tile" and glob.proj_rule == "package"
    assert both.proj_lat0_at(33.01, 0.0) == lat0["a"] and both.proj_lat0_at(34.2, 0.5) == lat0["b"]
    outside = (33.6, 0.25)
    t = both.tile_of_point(*outside)
    want = both.tiles[t].get("proj_lat0")
    assert both.proj_lat0_at(*outside) == (want if want is not None else both.proj_lat0)
    assert glob.proj_lat0_at(33.01, 0.0) == glob.proj_lat0_at(34.2, 0.5) == glob.proj_lat0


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



# --------------------------------------------------------------------------- G4: the router's runtime check
def test_runtime_path_guard_counts_checks_and_fails_closed(fx, monkeypatch):
    """Design 7.5: every route the router returns is counted and (by mode) checked against the package; a
    route with a disallowed edge or turn is never returned (PathViolationError) and is counted."""
    from opennav.tiles import PathViolationError
    from opennav.tiles.allowed import PathGuard
    store, params = fx["store"], fx["params"]
    router = TileRouter(store, params, path_check="all")
    good = router.route(near("A"), near("H"), WHEN)
    stats = router.path_guard.stats()
    assert {k: stats[k] for k in ("mode", "routes", "checked", "violations")} == \
        {"mode": "all", "routes": 1, "checked": 1, "violations": 0} and stats["seconds"] >= 0
    # a corrupted unpack: drop an edge from the middle, so a turn that is not stored appears
    bad = type(good)(**{**good.__dict__, "edges": good.edges[:1] + good.edges[2:]})
    with pytest.raises(PathViolationError, match="not allowed"):
        router.path_guard(bad)
    assert router.path_guard.violations == 1
    # sampling: one route in N, uniformly (routes N, 2N, ...: the first is not special); "off" only counts
    sampled = PathGuard(store, "sample:3")
    for _ in range(7):
        sampled(good)
    assert {k: sampled.stats()[k] for k in ("routes", "checked", "violations")} == \
        {"routes": 7, "checked": 2, "violations": 0}
    off = PathGuard(store, "off")
    off(bad)
    assert off.stats()["checked"] == 0 and off.stats()["routes"] == 1
    monkeypatch.setenv("OPENNAV_PATH_CHECK", "sample:2")
    assert TileRouter(store, params).path_guard.every == 2
    with pytest.raises(ValueError):
        PathGuard(store, "sample:0")


def _two_pass_violations(cache, refs):
    """The previous `PathChecker.violations` (edges by tile, then turns by tile), kept as the reference."""
    from opennav.tiles.keys import NONE32
    out, n = [], len(refs)
    head, by_tile = [None] * n, {}
    for i, ref in enumerate(refs):
        by_tile.setdefault(ref.tile, []).append(i)
    for t, idx in by_tile.items():
        with cache.acquire(t) as tile:
            xs = set(tile.c["x_edge_key"].tolist())
            for i in idx:
                ref = refs[i]
                if not 0 <= ref.local < tile.n_edges:
                    out.append((2 * i, f"edge {i}: local index {ref.local} outside tile {ref.tile}"))
                    continue
                if int(tile.c["edge_key"][ref.local]) != int(ref.key):
                    out.append((2 * i, f"edge {i}: key {int(ref.key):#x} is not stored at tile {ref.tile}/{ref.local}"))
                if int(ref.key) in xs:
                    out.append((2 * i, f"edge {i}: key {int(ref.key):#x} is denied for the profile (x-edge)"))
                head[i] = (int(tile.c["dst_tile"][ref.local]), int(tile.c["dst_slot"][ref.local]))
    turns = {}
    for i in range(n - 1):
        if head[i] is None:
            continue
        if head[i][1] == NONE32 or refs[i + 1].tile != head[i][0]:
            out.append((2 * i + 1, f"turn {i}: no stored turn from {int(refs[i].key):#x} onto {int(refs[i + 1].key):#x}"))
            continue
        turns.setdefault(head[i][0], []).append(i)
    for t, idx in turns.items():
        with cache.acquire(t) as tile:
            for i in idx:
                lo, hi = tile.arcs(head[i][1])
                if refs[i + 1].local not in set(tile.c["arc_out"][lo:hi].tolist()):
                    out.append((2 * i + 1, f"turn {i}: {int(refs[i].key):#x} -> {int(refs[i + 1].key):#x} "
                                           "is not an allowed turn"))
    return [m for _, m in sorted(out, key=lambda x: x[0])]


def test_path_checker_reads_each_route_tile_once_with_the_same_verdicts(grid):
    """The check reads a tile once per visit of the route (it used to read every tile twice: edges, then
    turns), and reports exactly what the two-pass check reported, on good and forged routes."""
    from opennav.tiles.allowed import PathChecker
    store, params = grid["store"], grid["params"]
    router = TileRouter(store, params, path_check="off")
    routes = []
    for o, d, when, traffic in grid_trips(40, seed=5):
        try:
            routes.append(router.route(o, d, dep(when), traffic).edges)
        except SnapError:
            continue
    assert any(len({e.tile for e in r}) >= 3 for r in routes)
    rng = random.Random(7)
    forged = []
    for r in routes[:12]:
        if len(r) < 4:
            continue
        r = list(r)
        k = rng.randrange(1, len(r) - 1)
        forged += [r[:k] + r[k + 1:], r[:k] + [EdgeRef(r[k].tile, 10 ** 6, r[k].key)] + r[k + 1:],
                   r[:k] + [EdgeRef(r[k].tile, r[k].local, r[k].key ^ 1)] + r[k + 1:], r[::-1]]
    found = 0
    for refs in routes + forged:
        tiny = PathChecker(store, cache_bytes=1)          # nothing survives between acquires
        got = tiny.violations(refs)
        visits = sum(1 for k, e in enumerate(refs) if k == 0 or e.tile != refs[k - 1].tile)
        assert tiny.cache.stats["misses"] == visits
        assert got == _two_pass_violations(PathChecker(store, cache_bytes=1).cache, refs)
        found += bool(got)
    assert found >= len(forged) // 2


@needs_native
def test_native_router_runs_the_runtime_path_guard(grid, tmp_path):
    from opennav.tiles.native import NativeTileRouter
    store, params = grid["store"], grid["params"]
    pages = tmp_path / "pages"
    prepare_pages(store, pages, params, fine_bounds=True, snap_index=True, transit_core=True)
    router = NativeTileRouter(store, params, pages=pages, cache_bytes=200_000, path_check="all")
    n = 0
    for o, d, when, traffic in grid_trips(30, seed=11):
        try:
            router.route(o, d, dep(when), traffic)
            n += 1
        except SnapError:
            continue
    st = router.path_guard.stats()
    assert n >= 20 and (st["routes"], st["checked"], st["violations"]) == (n, n, 0)


def test_batch_path_check_gives_the_path_checker_verdicts(grid):
    """`benchmarks.step8.batch_violations` (G4 at scale: each tile read once for all routes) flags exactly the
    routes `PathChecker` flags, on real routes and on forged ones (dropped edge, unknown local, wrong key, reversed)."""
    from benchmarks.step8 import batch_violations
    store, params = grid["store"], grid["params"]
    router = TileRouter(store, params, path_check="off")
    routes = []
    for o, d, when, traffic in grid_trips(40, seed=11):
        try:
            routes.append(list(router.route(o, d, dep(when), traffic).edges))
        except SnapError:
            continue
    assert len(routes) >= 20
    rng = random.Random(3)
    forged = []
    for r in routes[:10]:
        if len(r) < 4:
            continue
        k = rng.randrange(1, len(r) - 1)
        forged += [r[:k] + r[k + 1:], r[:k] + [EdgeRef(r[k].tile, 10 ** 6, r[k].key)] + r[k + 1:],
                   r[:k] + [EdgeRef(r[k].tile, r[k].local, r[k].key ^ 1)] + r[k + 1:], r[::-1]]
    items = routes + forged
    arrays = [(np.array([e.tile for e in r], np.int64), np.array([e.local for e in r], np.int64),
               np.array([e.key for e in r], np.uint64)) for r in items]
    bad, counts = batch_violations(store, arrays)
    want = [bool(PathChecker(store).violations(r)) for r in items]
    assert [i in bad for i in range(len(items))] == want
    assert not any(want[:len(routes)]) and sum(want[len(routes):]) >= len(forged) // 2
    assert counts["routes"] == len(items) and counts["edges"] == sum(len(r) for r in items)


def test_snap_order_consistency_against_the_build_graph(grid, tmp_path):
    """`benchmarks.step8 order-consistency`: a package's snap-order ranks follow its build graph's edge order."""
    from argparse import Namespace

    from benchmarks.step8 import order_consistency
    from opennav.tiles.snap import write_snap_order
    root = copy_package(grid["root"], tmp_path / "pkg")
    write_snap_order(grid["g"], root)
    grid["g"].save(tmp_path / "g.pkl")
    rep = order_consistency(Namespace(pkg=root, graph=tmp_path / "g.pkl", out=tmp_path / "o.json", margin_deg=0.05))
    assert rep["found_in_package"] == grid["g"].n_edges and rep["missing_from_package"] == 0
    assert rep["rank_inversions"] == 0 and rep["ranks_unique"]


def test_tile_gates_oracle_graph_can_be_given(grid, tmp_path, monkeypatch):
    """`tile_gates --graph`: the oracle graph comes from that file, not the region's graph.pkl."""
    import benchmarks.tile_gates as tg
    grid["g"].save(tmp_path / "g.pkl")
    monkeypatch.setattr(tg, "GRAPH_PATH", tmp_path / "g.pkl")
    assert tg._graph().n_edges == grid["g"].n_edges


def test_graph_save_accepts_a_str_path(grid, tmp_path):
    """`RoadGraph.save` takes a str path, as `RoadGraph.load` does (it used to need a Path)."""
    from opennav.engine.graph import RoadGraph
    path = tmp_path / "sub" / "g.pkl"
    grid["g"].save(str(path))
    g = RoadGraph.load(str(path))
    assert g.n_edges == grid["g"].n_edges and np.array_equal(g.src, grid["g"].src)
