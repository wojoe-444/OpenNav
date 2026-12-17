"""Tile-level hgv@1: the two-tile fixture's hgv items (docs/national-tiles.md section 10) and P7 on tiles.

An hgv@1 package is cut from `build_graph(profile=HGV1)` (in-memory builder) or streamed with
`profile="hgv@1"`: its own allowed edges, turn arcs, bans and node context. hgv@1 uses the car cost model, as
its monolithic oracle `Router(build_graph(profile=HGV1))` does. Every route must equal that oracle; every
unpacked edge must be allowed for hgv@1; car shortcuts queried as hgv (and the reverse) fail closed.
"""
from __future__ import annotations

import json
import random
import sys
from pathlib import Path

import pytest

from opennav.engine import access as A
from opennav.engine.graph import build_graph
from opennav.engine.profile import CostModel, Params
from opennav.engine.search import Router
from opennav.tiles import (SnapError, TileMismatchError, TileRouter, TileStore, build_tiles_from_parquet,
                           check_build_parity, edge_key, parity_ok)
from opennav.tiles.allowed import PathChecker
from opennav.tiles.build import manifest_hash
from opennav.tiles.native_pages import QueryPages, prepare_pages
from opennav.tiles.stream import build_tiles_streaming

sys.path.insert(0, str(Path(__file__).parent))
from test_tiles import CUT, P, ROUTES, WHEN, assert_same, fixture_rows, key_of, near, oracle_route, write_parquet  # noqa: E402,E501
from test_tile_gates import MonoChecker, mono_index, needs_native  # noqa: E402
from test_stream_build import TINY, rich_rows, same_package  # noqa: E402

Q = lambda *a: None  # noqa: E731


@pytest.fixture(scope="module")
def hx(tmp_path_factory):
    d = tmp_path_factory.mktemp("hgv")
    pqt = write_parquet(fixture_rows(), d / "segments.parquet")
    params = Params()
    out = {}
    for prof in (A.CAR1, A.HGV1):
        g = build_graph(pqt, log=Q, profile=prof)
        root = d / prof.name
        build_tiles_from_parquet(pqt, root, params=params, boundaries=CUT, data_version="fixture-1", log=Q,
                                 profile=prof)
        model = CostModel(g, params)
        out[prof.key] = dict(g=g, model=model, oracle=Router(g, model), out=root,
                             store=TileStore(root, verify="full"), params=params)
    out["pq"], out["dir"], out["params"] = pqt, d, params
    return out


def seg_of(g, key):
    return next(g.seg_ids[g.seg_idx[e]] for e in range(g.n_edges) if key_of(g, e) == key)


def keys_in(store):
    return [k for t in range(store.n_tiles) for k in store.load(t).c["edge_key"].tolist()]


# --------------------------------------------------------------------------- 1. build
def test_hgv_package_equals_its_oracle_and_holds_the_truck_route(hx):
    car, hgv = hx["car@1"], hx["hgv@1"]
    rep = check_build_parity(hgv["store"], hgv["g"], hx["params"])
    assert parity_ok(rep), rep
    m = hgv["store"].manifest
    assert m["profile"] == "hgv@1" and m["profile_content_hash"] == A.HGV1.content_hash
    assert car["store"].manifest["profile"] == "car@1" and "profile_content_hash" not in car["store"].manifest
    hk, ck = keys_in(hgv["store"]), keys_in(car["store"])
    assert len(hk) == len(set(hk)) and len(ck) == len(set(ck))               # one owner per edge
    # the HGV crossing: once per direction hgv@1 allows (both), and never in the car view
    truck = [edge_key("HGV", 0, True), edge_key("HGV", 0, False)]
    assert all(hk.count(k) == 1 for k in truck) and not set(truck) & set(ck)
    # BC: one-way east for cars; denied to the 4.0 m truck by its 3.0 m height rule (both directions)
    bc = [edge_key("BC", 0, True), edge_key("BC", 0, False)]
    assert bc[0] in ck and bc[1] not in ck and not set(bc) & set(hk)
    # x-edges are the other profile's: pieces hgv@1 denies and car@1 allows (BC eastbound), and vice versa
    hx_keys = {x["edge_key"] for t in range(2) for x in hgv["store"].load(t).x_edges()}
    cx_keys = {x["edge_key"] for t in range(2) for x in car["store"].load(t).x_edges()}
    assert hx_keys == set(ck) - set(hk) == {bc[0]}
    assert cx_keys == set(hk) - set(ck) == set(truck)


def test_hgv_bans_and_node_context_are_its_own(hx):
    """TURN-1/TURN-3 involve BC, which hgv@1 may not use, so only TURN-2 remains a ban for the truck. Node
    context (stored per node, checked against the oracle's by `check_build_parity`) is the hgv graph's:
    at F the truck sees one more road (the HGV piece), at B one fewer (BC)."""
    car, hgv = hx["car@1"], hx["hgv@1"]
    assert len(car["g"].banned) == 3 and len(hgv["g"].banned) == 1
    assert hgv["store"].manifest["totals"]["bans"] == 1

    def roads(st):
        out = {}
        for t in range(2):
            c = st.load(t).c
            # by position: a node key hashes the smallest piece end the *profile* uses, so it may differ
            out.update(zip(zip(c["node_lat"].tolist(), c["node_lon"].tolist()), c["node_roads"].tolist()))
        return out
    rc, rh = roads(car["store"]), roads(hgv["store"])
    assert set(rc) == set(rh) and any(rc[k] != rh[k] for k in rc)


# --------------------------------------------------------------------------- 4. routes
@pytest.mark.parametrize("traffic,when", [(False, None), (True, WHEN)])
@pytest.mark.parametrize("a,b", ROUTES)
def test_hgv_routes_match_the_hgv_oracle(hx, a, b, traffic, when):
    h = hx["hgv@1"]
    router = TileRouter(h["store"], hx["params"], profile="hgv@1")
    got = assert_same(h, router, near(a), near(b), when, traffic)
    assert got.edges


def test_hgv_same_edge_and_one_tile_cache(hx):
    h = hx["hgv@1"]
    small = TileRouter(h["store"], hx["params"], profile="hgv@1", cache_bytes=1)   # evict between every step
    lon, lat = P["A"]
    o, d = (lat - 0.0003, lon + 0.0001), (lat - 0.0006, lon + 0.0001)
    assert_same(h, small, o, d)
    assert_same(h, small, d, o)
    for a, b in ROUTES:
        assert_same(h, small, near(a), near(b))


# --------------------------------------------------------------------------- 5. restrictions
def test_hgv_uses_the_truck_route_and_never_bc_car_never_uses_it(hx):
    car, hgv = hx["car@1"], hx["hgv@1"]
    rh = TileRouter(hgv["store"], hx["params"], profile="hgv@1")
    rc = TileRouter(car["store"], hx["params"])
    used_h = [seg_of(hgv["g"], e.key) for e in rh.route(near("A"), near("H"), WHEN).edges]
    assert "HGV" in used_h                                          # A->H: the truck crossing is cheaper
    for a, b in ROUTES:
        for when in (None, WHEN):
            for e in rh.route(near(a), near(b), when, when is not None).edges:
                assert seg_of(hgv["g"], e.key) != "BC"
            for e in rc.route(near(a), near(b), when, when is not None).edges:
                assert seg_of(car["g"], e.key) != "HGV"
    # the truck's A->H is strictly cheaper than the best route without the HGV piece (the car's)
    want = oracle_route(hgv, near("A"), near("H"))
    assert "HGV" in {seg_of(hgv["g"], k) for k in want["keys"]}


# --------------------------------------------------------------------------- 6. shortcut validity
def test_profile_keys_fail_closed(hx, tmp_path):
    car, hgv, params = hx["car@1"], hx["hgv@1"], hx["params"]
    pages = tmp_path / "car-pages"
    prepare_pages(car["store"], pages, params)
    with pytest.raises(TileMismatchError, match="profile"):
        QueryPages(car["store"], pages, params, 10 ** 8, profile="hgv@1")     # car overlay queried as hgv
    hp = tmp_path / "hgv-pages"
    prepare_pages(hgv["store"], hp, params)
    QueryPages(hgv["store"], hp, params, 10 ** 8, profile="hgv@1")           # the right key opens
    with pytest.raises(TileMismatchError, match="profile"):
        QueryPages(hgv["store"], hp, params, 10 ** 8, profile="car@1")       # hgv overlay queried as car
    with pytest.raises(TileMismatchError, match="profile"):
        TileRouter(hgv["store"], params)                                    # default car router
    # a package built with another definition of hgv@1
    import shutil
    other = tmp_path / "pkg"
    shutil.copytree(hgv["out"], other)
    m = json.loads((other / "manifest.json").read_text())
    m["profile_content_hash"] = "0" * 64
    m["manifest_hash"] = manifest_hash(m)
    (other / "manifest.json").write_text(json.dumps(m))
    with pytest.raises(TileMismatchError, match="definition"):
        TileRouter(TileStore(other), params, profile="hgv@1")


def test_every_hgv_edge_is_allowed_for_hgv(hx):
    h = hx["hgv@1"]
    router = TileRouter(h["store"], hx["params"], profile="hgv@1")
    checker = PathChecker(h["store"])
    mono = MonoChecker(*mono_index(h["g"])[:2])
    car_mono = MonoChecker(*mono_index(hx["car@1"]["g"])[:2])
    outside_car = 0
    for a, b in ROUTES:
        r = router.route(near(a), near(b), WHEN)
        assert checker.violations(r.edges) == [] and mono.violations([e.key for e in r.edges]) == 0
        outside_car += car_mono.violations([e.key for e in r.edges])
    assert outside_car > 0      # the checker sees the difference: hgv routes leave the car graph


@needs_native
def test_hgv_route_through_the_overlay_equals_the_oracle(hx, tmp_path):
    from opennav.tiles.native import NativeTileRouter
    h, params = hx["hgv@1"], hx["params"]
    pages = tmp_path / "pages"
    prepare_pages(h["store"], pages, params, fine_bounds=True, snap_index=True, transit_core=True)
    router = NativeTileRouter(h["store"], params, pages=pages, profile="hgv@1", cache_bytes=200_000)
    checker = PathChecker(h["store"])
    for a, b in ROUTES:
        for traffic, when in ((False, None), (True, WHEN)):
            got = assert_same(h, router, near(a), near(b), when, traffic)
            assert checker.violations(got.edges) == []
    with pytest.raises(TileMismatchError, match="profile"):
        NativeTileRouter(h["store"], params, pages=pages)                    # as car: refused


# --------------------------------------------------------------------------- streaming builder
@pytest.mark.parametrize("seed", [None, 3, 6])
def test_streaming_hgv_is_byte_identical_to_the_in_memory_hgv_builder(tmp_path, seed):
    rows = fixture_rows() if seed is None else rich_rows(random.Random(seed))
    pqt = write_parquet(rows, tmp_path / "s.parquet")
    a, b = tmp_path / "mem", tmp_path / "stream"
    kw = dict(boundaries=CUT) if seed is None else dict(tile_target_edges=10)
    build_tiles_from_parquet(pqt, a, params=Params(), data_version="t", log=Q, profile="hgv@1", **kw)
    m = build_tiles_streaming(pqt, b, params=Params(), data_version="t", log=Q, workers=1, tuning=TINY,
                              profile="hgv@1", **kw)
    assert m["profile"] == "hgv@1"
    assert same_package(a, b)
    g = build_graph(pqt, log=Q, profile=A.HGV1)
    assert parity_ok(check_build_parity(TileStore(b, verify="full"), g, Params()))
    if seed is not None:        # and the car package of the same rows differs (the profiles really differ)
        c = tmp_path / "car"
        build_tiles_from_parquet(pqt, c, params=Params(), data_version="t", log=Q, **kw)
        assert sorted(keys_in(TileStore(c))) != sorted(keys_in(TileStore(a)))
