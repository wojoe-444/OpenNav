"""Offline tests for the tile package: two-tile fixture, boundary turns/edges, cross-tile parity against the
monolithic engine (the oracle), bounded cache, integrity, determinism and preserved vehicle metadata."""
from __future__ import annotations

import json
import math
import random
import shutil
import struct
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from opennav.engine.graph import F_RESTRICTED, build_graph
from opennav.engine.profile import CostModel, Params
from opennav.engine.search import Router, traversed_fractions
from opennav.tiles import (SearchLimitError, SnapError, TileIntegrityError, TileMismatchError, TileRouter,
                           TileStore, build_tiles, build_tiles_from_parquet, check_build_parity, edge_key, morton,
                           parity_ok)
from opennav.tiles.vehicle import heavy_access, normalize_vehicle

S = 0.01
L = 33.0
CUT = [2 ** 63]  # Morton boundary == the vertical line lon = 0
TZ = ZoneInfo("America/New_York")
WHEN = datetime(2026, 11, 18, 8, 0, tzinfo=TZ)


def wkb(coords):
    return struct.pack("<BII", 1, 2, len(coords)) + b"".join(struct.pack("<dd", x, y) for x, y in coords)


def seg(id_, coords, conns, cls="residential", name=None, access=None, routes=None, speed=None, bans=None):
    return {
        "id": id_, "names": {"primary": name} if name else None, "class": cls, "subclass": None,
        "connectors": [{"connector_id": c, "at": a} for c, a in conns], "road_flags": None,
        "access_restrictions": access, "speed_limits": speed, "prohibited_transitions": bans,
        "routes": routes, "destinations": None, "geometry": wkb(coords),
    }


P = {"A": (-2 * S, L + S), "B": (-S, L + S), "C": (S, L + S), "D": (2 * S, L + S),
     "E": (-2 * S, L), "F": (-S, L), "G": (S, L), "H": (2 * S, L), "X": (3 * S, L),
     "J1": (-S, L + 0.5 * S), "J2": (S, L + 0.5 * S)}
HEIGHT_3M = [{"dimension": "height", "comparison": "greater_than", "value": 3.0, "unit": "m"}]


def fixture_rows():
    two = lambda a, b: ([P[a], P[b]], [(a, 0), (b, 1)])  # noqa: E731
    rows = [
        seg("AB", *two("A", "B"), name="Oak", bans=[{"sequence": [{"connector_id": "B", "segment_id": "BC"}],
                                                      "when": {"heading": "forward"}}]),   # TURN-1
        seg("EF", *two("E", "F"), name="Elm"),
        seg("AE", *two("A", "E"), name="First"),
        seg("BF", [P["B"], P["J1"], P["F"]], [("B", 0), ("J1", 0.5), ("F", 1)], name="Second"),
        seg("CD", *two("C", "D"), name="Pine", bans=None),
        seg("GH", *two("G", "H"), name="Cedar"),
        seg("DH", *two("D", "H"), name="Third"),
        seg("CG", [P["C"], P["J2"], P["G"]], [("C", 0), ("J2", 0.5), ("G", 1)], name="Fourth"),
        # crossing, one-way east, with a height rule the car oracle ignores; TURN-3 (vehicle-conditioned ban)
        seg("BC", *two("B", "C"), name="Bridge Street", access=[
            {"access_type": "denied", "when": {"heading": "backward"}, "between": None},
            {"access_type": "denied", "when": {"vehicle": HEIGHT_3M}, "between": None}],
            bans=[{"sequence": [{"connector_id": "C", "segment_id": "CD"}], "when": {"vehicle": HEIGHT_3M}}]),
        # fast crossing; TURN-2 (its from-edge is the crossing)
        seg("FG", *two("F", "G"), cls="primary", name="Main Street", routes=[{"network": "US:US", "ref": "41"}],
            speed=[{"max_speed": {"value": 45, "unit": "mph"}}],
            bans=[{"sequence": [{"connector_id": "G", "segment_id": "GH"}], "when": {"heading": "forward"}}]),
        seg("GATE", [P["J1"], P["J2"]], [("J1", 0), ("J2", 1)], cls="service", name="Gate Road",
            access=[{"access_type": "allowed", "when": {"using": ["at_destination"]}, "between": None}]),
        # tail and head both west, geometry bulges east across the cut
        seg("K", [P["B"], (0.8 * S, L + 0.75 * S), (0.8 * S, L + 0.25 * S), P["F"]], [("B", 0), ("F", 1)], name="Bulge"),
        # car-denied, truck-allowed crossing
        seg("HGV", *two("F", "C"), name="Truck Route", access=[
            {"access_type": "denied", "when": {"mode": ["car"]}, "between": None},
            {"access_type": "allowed", "when": {"mode": ["hgv"]}, "between": None}]),
        seg("HX", *two("H", "X"), name="Stub"),
    ]
    return rows


def write_parquet(rows, path):
    pq.write_table(pa.Table.from_pylist(rows), path)
    return path


@pytest.fixture(scope="module")
def fx(tmp_path_factory):
    d = tmp_path_factory.mktemp("fx")
    pqt = write_parquet(fixture_rows(), d / "segments.parquet")
    g = build_graph(pqt, log=lambda *_: None)
    params = Params()
    out = d / "pkg"
    build_tiles_from_parquet(pqt, out, params=params, boundaries=CUT, data_version="fixture-1", log=lambda *_: None)
    model = CostModel(g, params)
    return dict(dir=d, pq=pqt, g=g, params=params, model=model, oracle=Router(g, model), out=out,
                store=TileStore(out, verify="full"))


def key_of(g, e):
    return edge_key(g.seg_ids[g.seg_idx[e]], int(g.piece_idx[e]), bool(g.forward[e]))


def oracle_route(fx, o, d, when=WHEN, traffic=True):
    g, r = fx["g"], fx["oracle"]
    src, dst = r.snap(*o), r.snap(*d)
    (path,) = r.search(src, dst, when, traffic=traffic, alternatives=0)
    times, turns = r.path_times(path)
    lens = g.length_m[path.edges] * traversed_fractions(len(path.edges), path.start_frac, path.end_frac)
    return dict(cost=path.cost, keys=[key_of(g, e) for e in path.edges], dist=float(lens.sum()),
                dur=float((times + turns).sum()), src=src, dst=dst)


def near(name, dlat=0.0002, dlon=0.0003):
    lon, lat = P[name]
    return (lat + dlat, lon + dlon)


def assert_same(fx, router, o, d, when=WHEN, traffic=True):
    want = oracle_route(fx, o, d, when, traffic)
    got = router.route(o, d, when, traffic)
    assert got.cost == pytest.approx(want["cost"], rel=1e-9, abs=1e-6)
    assert [e.key for e in got.edges] == want["keys"]
    assert got.distance_m == pytest.approx(want["dist"], rel=1e-9)
    assert got.duration_s == pytest.approx(want["dur"], rel=1e-9)
    return got


# --------------------------------------------------------------------------- partition / build
def test_morton_cut_is_the_line_lon_zero():
    lats = np.array([-80.0, 0.0, 33.0, 80.0])
    west, east = morton(lats, np.full(4, -1e-6)), morton(lats, np.full(4, 0.0))
    assert (west < np.uint64(2 ** 63)).all() and (east >= np.uint64(2 ** 63)).all()
    assert morton(33.0, 0.0)[0] == morton(33.0, 0.0)[0]


def test_two_tile_build_and_ownership(fx):
    st, g = fx["store"], fx["g"]
    assert st.n_tiles == 2
    rep = check_build_parity(st, g, fx["params"])
    assert parity_ok(rep), rep
    assert rep["cross_tile_arcs"] > 0 and rep["arcs"] == rep["arcs_expected"]
    # every edge is owned by the tile of its tail (west tail < lon 0)
    tails = {key_of(g, e): int(g.node_lon[g.src[e]] >= 0) for e in range(g.n_edges)}
    seen = {}
    for t in range(2):
        for k in st.load(t).c["edge_key"].tolist():
            assert k not in seen
            seen[k] = t
    assert seen == tails
    # crossing pieces: BC (west tail), FG both ways, GATE both ways, CG halves, K's geometry is west-owned
    crossing = [e for e in range(g.n_edges) if (g.node_lon[g.src[e]] >= 0) != (g.node_lon[g.dst[e]] >= 0)]
    assert len(crossing) >= 5
    has_out = set(g.src.tolist())
    for t in range(2):
        tile = st.load(t)
        ghosts = set(tile.c["ghost_key"].tolist())
        want = {key_of(g, e) for e in crossing if (g.node_lon[g.dst[e]] >= 0) == bool(t) and g.dst[e] in has_out}
        assert ghosts == want  # ghosts exist for exactly the cross-cut arcs' incoming edges, nowhere else
        # a ghost is never a locally owned edge
        assert not ghosts & set(tile.c["edge_key"].tolist())


def test_boundary_turn_restrictions(fx):
    """TURN-1 (to-edge crossing), TURN-2 (from-edge crossing), TURN-3 (vehicle-conditioned, applies to cars)."""
    st, g = fx["store"], fx["g"]
    arcs = set()
    for t in range(2):
        tile = st.load(t)
        c = tile.c
        in_keys = np.concatenate([c["edge_key"], c["ghost_key"]]).tolist()
        arcs |= {(in_keys[a], int(c["edge_key"][o])) for a, o in zip(c["arc_in"].tolist(), c["arc_out"].tolist())}

    def k(seg_id, fwd):
        e = next(e for e in range(g.n_edges) if g.seg_ids[g.seg_idx[e]] == seg_id and bool(g.forward[e]) == fwd)
        return key_of(g, e)
    ab_f, bc_f, fg_f, gh_f, cd_f = k("AB", True), k("BC", True), k("FG", True), k("GH", True), k("CD", True)
    assert len(g.banned) == 3  # one per ban rule; heading filters keep them to one edge pair each
    assert (ab_f, bc_f) not in arcs      # TURN-1: from west edge onto the crossing
    assert (fg_f, gh_f) not in arcs      # TURN-2: from the crossing (ghost-in) onto an east edge
    assert (bc_f, cd_f) not in arcs      # TURN-3: vehicle-conditioned ban still applied to cars
    # the neighbouring, unbanned turns at the same nodes exist
    assert any(a == ab_f for a, _ in arcs) and any(a == fg_f for a, _ in arcs) and any(a == bc_f for a, _ in arcs)
    # and each banned pair's from-edge is a ghost in exactly the tile that owns the arc where applicable
    east = st.load(1)
    assert fg_f in set(east.c["ghost_key"].tolist()) and bc_f in set(east.c["ghost_key"].tolist())


ROUTES = [("A", "H"), ("H", "A"), ("E", "D"), ("D", "E"), ("B", "G"), ("A", "E"), ("C", "H")]


@pytest.mark.parametrize("traffic,when", [(False, None), (True, WHEN)])
@pytest.mark.parametrize("a,b", ROUTES)
def test_routes_match_monolithic_oracle(fx, a, b, traffic, when):
    router = TileRouter(fx["store"], fx["params"])
    got = assert_same(fx, router, near(a), near(b), when, traffic)
    assert got.edges


def test_cross_boundary_routes_actually_cross(fx):
    router = TileRouter(fx["store"], fx["params"])
    got = assert_same(fx, router, near("A"), near("H"))
    assert got.tiles_touched == 2
    keys = {e.tile for e in got.edges}
    assert keys == {0, 1}


def test_car_never_uses_one_way_or_denied_edges(fx):
    g = fx["g"]
    router = TileRouter(fx["store"], fx["params"])
    got = router.route(near("H"), near("A"), WHEN)
    used = {g.seg_ids[g.seg_idx[next(e for e in range(g.n_edges) if key_of(g, e) == r.key)]] for r in got.edges}
    assert "HGV" not in used and "BC" not in used  # BC is one-way east, HGV is car-denied


def test_same_edge_and_in_tile_pairs(fx):
    router = TileRouter(fx["store"], fx["params"])
    lon, lat = P["A"]
    o, d = (lat - 0.0003, lon + 0.0001), (lat - 0.0006, lon + 0.0001)  # same edge (AE), ahead and behind
    assert_same(fx, router, o, d)
    assert_same(fx, router, d, o)
    assert_same(fx, router, near("A"), near("F"))


def test_restricted_gate_penalty_applies_across_the_cut(fx):
    g = fx["g"]
    gate = [e for e in range(g.n_edges) if g.seg_ids[g.seg_idx[e]] == "GATE"]
    assert len(gate) == 2 and all(g.flags[e] & F_RESTRICTED for e in gate)
    router = TileRouter(fx["store"], fx["params"])
    # a trip that starts on the gate and ends east: route costs include the restricted-entry penalty
    lon, lat = P["J1"]
    o, d = (lat, lon + 0.3 * S), near("D")
    assert_same(fx, router, o, d)


# --------------------------------------------------------------------------- snapping
def test_snap_foreign_geometry_and_cut_points(fx):
    router, oracle = TileRouter(fx["store"], fx["params"]), fx["oracle"]
    g = fx["g"]
    # in the east tile, nearest edge is the west-owned bulge K
    pt = (L + 0.35 * S, 0.8 * S - 0.0001)
    assert fx["store"].tile_of_point(*pt) == 1
    s = router.snap(*pt)
    assert {e.tile for e, _ in s.edges} == {0}
    assert {g.seg_ids[g.seg_idx[next(i for i in range(g.n_edges) if key_of(g, i) == e.key)]] for e, _ in s.edges} == {"K"}
    # points on and within 1 m of the cut: identical edge sets and fractions as the oracle
    for dlon in (-1e-5, -1e-6, 0.0, 1e-6, 1e-5):
        for lat in (L + 0.2 * S, L + 0.8 * S, L + 0.5 * S + 0.0004):
            pt = (lat, dlon)
            want = oracle.snap(*pt)
            got = router.snap(*pt)
            if got.tie:
                continue
            assert sorted(key_of(g, e) for e, _ in want.edges) == sorted(e.key for e, _ in got.edges)
            wf = {key_of(g, e): f for e, f in want.edges}
            for er, f in got.edges:
                assert f == pytest.approx(wf[er.key], abs=1e-6)
            assert got.dist_m == pytest.approx(want.dist_m, abs=1e-6)


def test_snap_outside_radius_is_an_exclusion_not_a_route(fx):
    router = TileRouter(fx["store"], fx["params"], r_max_m=2000.0)
    with pytest.raises(SnapError):
        router.snap(L + 1.0, 0.0)
    far = TileRouter(fx["store"], fx["params"], r_max_m=2000.0)
    with pytest.raises(SnapError):
        far.route((L + 1.0, 0.0), near("A"), WHEN)


# --------------------------------------------------------------------------- cache / independence
def test_results_do_not_depend_on_cache_size_or_tile_order(fx):
    pairs = [(near(a), near(b)) for a, b in ROUTES]
    ref = []
    big = TileRouter(fx["store"], fx["params"], cache_bytes=10 ** 9)
    for o, d in pairs:
        r = big.route(o, d, WHEN)
        ref.append((r.cost, [e.key for e in r.edges], r.distance_m, r.duration_s))
    assert big.cache.stats["evictions"] == 0
    tile_bytes = max(t["bytes"] for t in fx["store"].tiles)
    for cap in (0, tile_bytes, 3 * tile_bytes):
        small = TileRouter(fx["store"], fx["params"], cache_bytes=cap)
        order = list(range(len(pairs)))[::-1]
        out = {}
        for i in order:  # also a different query order
            r = small.route(*pairs[i], WHEN)
            out[i] = (r.cost, [e.key for e in r.edges], r.distance_m, r.duration_s)
        assert [out[i] for i in range(len(pairs))] == ref  # bitwise equal
        if cap < 2 * tile_bytes:
            assert small.cache.stats["evictions"] > 0
        assert small.cache.bytes <= max(cap, 0) + tile_bytes or len(small.cache) <= 1


def test_cache_is_bounded_by_bytes(fx):
    tile_bytes = max(t["bytes"] for t in fx["store"].tiles)
    router = TileRouter(fx["store"], fx["params"], cache_bytes=1)  # smaller than any tile
    router.route(near("A"), near("H"), WHEN)
    s = router.cache.stats
    assert s["over_budget"] > 0 and s["evictions"] > 0
    assert len(router.cache) == 0  # nothing stays resident once unpinned
    assert router.cache.bytes == 0
    assert s["bytes_read"] > 0 and s["misses"] >= 2  # reads are counted


def test_max_states_cap_fails_the_trip_not_the_heap(fx):
    router = TileRouter(fx["store"], fx["params"], max_states=3)
    with pytest.raises(SearchLimitError):
        router.route(near("A"), near("H"), WHEN)


def test_derived_weights_match_oracle_by_key(fx):
    g, model = fx["g"], fx["model"]
    router = TileRouter(fx["store"], fx["params"])
    want = {key_of(g, e): t for e, t in enumerate(model.edge_times(WHEN, traffic=True))}
    for t in range(2):
        with router.cache.acquire(t) as tile:
            d = tile.derive(fx["params"], WHEN, True)
            for i, k in enumerate(tile.c["edge_key"].tolist()):
                assert d["edge_time"][i] == pytest.approx(want[k], rel=1e-12)


# --------------------------------------------------------------------------- integrity
def copy_pkg(fx, tmp_path):
    dst = tmp_path / "pkg"
    shutil.copytree(fx["out"], dst)
    return dst


def test_tampered_tile_fails_closed(fx, tmp_path):
    pkg = copy_pkg(fx, tmp_path)
    f = pkg / "tiles" / "00001.otile"
    b = bytearray(f.read_bytes())
    b[-9] ^= 0x01  # same size, one flipped bit in the data
    f.write_bytes(bytes(b))
    TileStore(pkg)  # manifest-level open passes (sizes match) ...
    with pytest.raises(TileIntegrityError, match="SHA-256"):
        TileRouter(TileStore(pkg), fx["params"]).route(near("A"), near("H"), WHEN)  # ... but use fails
    with pytest.raises(TileIntegrityError, match="SHA-256"):
        TileStore(pkg, verify="full")


def test_truncated_missing_extra_and_manifest_tampering(fx, tmp_path):
    pkg = copy_pkg(fx, tmp_path)
    (pkg / "tiles" / "00000.otile").write_bytes((pkg / "tiles" / "00000.otile").read_bytes()[:-5])
    with pytest.raises(TileIntegrityError, match="size"):
        TileStore(pkg)
    pkg = copy_pkg(fx, tmp_path / "b")
    (pkg / "tiles" / "00001.otile").unlink()
    with pytest.raises(TileIntegrityError, match="missing"):
        TileStore(pkg)
    pkg = copy_pkg(fx, tmp_path / "c")
    (pkg / "tiles" / "00009.otile").write_bytes(b"x")
    with pytest.raises(TileIntegrityError, match="not listed"):
        TileStore(pkg)
    pkg = copy_pkg(fx, tmp_path / "d")
    m = json.loads((pkg / "manifest.json").read_text())
    m["tiles"][0]["sha256"] = "0" * 64  # an attacker fixing a hash without re-chaining the manifest
    (pkg / "manifest.json").write_text(json.dumps(m))
    with pytest.raises(TileIntegrityError, match="manifest hash"):
        TileStore(pkg)
    pkg = copy_pkg(fx, tmp_path / "e")
    (pkg / "manifest.json").unlink()
    with pytest.raises(TileIntegrityError, match="manifest"):
        TileStore(pkg)


def test_tile_from_another_package_is_refused(fx, tmp_path):
    other = tmp_path / "other"
    build_tiles_from_parquet(fx["pq"], other, params=fx["params"], boundaries=CUT, data_version="fixture-2",
                             log=lambda *_: None)
    pkg = copy_pkg(fx, tmp_path / "mix")
    # drop a tile of another data_version in, and make the manifest agree with its bytes: header check still refuses
    shutil.copy(other / "tiles" / "00000.otile", pkg / "tiles" / "00000.otile")
    m = json.loads((pkg / "manifest.json").read_text())
    b = (pkg / "tiles" / "00000.otile").read_bytes()
    import hashlib
    from opennav.tiles.build import manifest_hash
    m["tiles"][0].update(sha256=hashlib.sha256(b).hexdigest(), bytes=len(b))
    m["manifest_hash"] = manifest_hash(m)
    (pkg / "manifest.json").write_text(json.dumps(m))
    with pytest.raises(TileIntegrityError, match="version"):
        TileStore(pkg).load(0)


def test_params_baked_into_stored_columns_are_checked(fx):
    bad = Params()
    bad.urban_radius_m = 999.0
    with pytest.raises(TileMismatchError, match="urban_radius_m"):
        TileRouter(fx["store"], bad)
    ok = Params()
    ok.signal_delay_s = 30.0  # turn/time parameters need no rebuild
    TileRouter(fx["store"], ok).route(near("A"), near("H"), WHEN)


def test_rebuild_from_shuffled_rows_is_byte_identical(fx, tmp_path):
    rows = fixture_rows()
    random.Random(7).shuffle(rows)
    pqt = write_parquet(rows, tmp_path / "shuffled.parquet")
    out = tmp_path / "pkg"
    build_tiles_from_parquet(pqt, out, params=fx["params"], boundaries=CUT, data_version="fixture-1",
                             log=lambda *_: None)
    a = json.loads((out / "manifest.json").read_text())["tiles"]
    b = json.loads((fx["out"] / "manifest.json").read_text())["tiles"]
    assert [t["sha256"] for t in a] == [t["sha256"] for t in b]


# --------------------------------------------------------------------------- vehicle metadata
def test_vehicle_rules_and_car_denied_edges_are_preserved(fx):
    g, st = fx["g"], fx["store"]
    # BC: the car graph ignores the height rule; the tile keeps it, normalised
    bc = next(e for e in range(g.n_edges) if g.seg_ids[g.seg_idx[e]] == "BC")
    k = key_of(g, bc)
    found = None
    for t in range(2):
        tile = st.load(t)
        ix = np.nonzero(tile.c["edge_key"] == np.uint64(k))[0]
        if len(ix):
            found = tile.vehicle_rules_of(int(ix[0]))
    assert found and found[0]["access_type"] == "denied"
    pred = found[0]["vehicle"][0]
    assert (pred["dimension"], pred["comparison"], pred["value_si"]) == ("height", "greater_than", 3.0)
    # HGV: absent from the car graph (and so from routable edges), present once per direction as non-routable
    assert all(g.seg_ids[g.seg_idx[e]] != "HGV" for e in range(g.n_edges))
    xs = [x for t in range(2) for x in st.load(t).x_edges()]
    assert len(xs) == 2 and len({x["piece_key"] for x in xs}) == 1
    routable = {k_ for t in range(2) for k_ in st.load(t).c["edge_key"].tolist()}
    assert not routable & {x["edge_key"] for x in xs}
    tot = st.manifest["totals"]
    assert tot["x_edges"] == 2 and tot["edges_with_vehicle_rules"] >= 1 and tot["bans_with_vehicle_condition"] == 1
    assert st.manifest["vehicle_metadata"] == "present"
    assert any("truck router" in s for s in st.manifest["limitations"])
    # the router never takes the car-denied piece even though it is stored
    r = TileRouter(st, fx["params"]).route(near("F"), near("C"), WHEN)
    assert all(e.key not in {x["edge_key"] for x in xs} for e in r.edges)


def test_graph_only_build_says_vehicle_metadata_is_absent(fx, tmp_path):
    m = build_tiles(fx["g"], tmp_path / "g", params=fx["params"], boundaries=CUT, log=lambda *_: None)
    assert m["vehicle_metadata"] == "absent-or-none-found" and m["totals"]["x_edges"] == 0


def test_vehicle_predicate_normalisation_and_heavy_access():
    n = normalize_vehicle([{"dimension": "weight", "comparison": "greater_than", "value": 10, "unit": "t"},
                           {"dimension": "height", "comparison": "greater_than", "value": 10, "unit": "ft"},
                           {"dimension": "length", "comparison": "greater_than", "value": 5, "unit": "parsec"}])
    assert n[0]["value_si"] == 10_000.0 and n[1]["value_si"] == pytest.approx(3.048) and n[2]["value_si"] is None
    assert n[2]["value"] == 5 and n[2]["unit"] == "parsec"  # nothing is lost when a unit is unknown
    deny_car = [{"access_type": "denied", "when": {"mode": ["car"]}}, {"access_type": "allowed", "when": {"mode": ["hgv"]}}]
    assert heavy_access(deny_car, 0.5, "forward")
    assert not heavy_access([{"access_type": "denied", "when": None}], 0.5, "forward")
    assert not heavy_access([{"access_type": "denied", "when": {"mode": ["hgv"]}}], 0.5, "forward")
    assert heavy_access([{"access_type": "denied", "when": {"mode": ["foot"]}}], 0.5, "forward")


# --------------------------------------------------------------------------- many tiles, random pairs
def grid_rows(rng, nx=9, ny=7, step=0.004):
    lon0, lat0 = -nx * step / 2 + 0.0005, 33.0
    pt = lambda i, j: (lon0 + i * step, lat0 + j * step)  # noqa: E731
    rows = []
    for j in range(ny):
        for i in range(nx):
            for di, dj, tag in ((1, 0, "h"), (0, 1, "v")):
                if i + di >= nx or j + dj >= ny:
                    continue
                a, b = f"n{i}_{j}", f"n{i + di}_{j + dj}"
                cls = rng.choice(["residential", "residential", "tertiary", "primary", "service"])
                if tag == "h" and j in (2, 4):
                    cls = "primary"
                access = None
                roll = rng.random()
                if roll < 0.12:
                    access = [{"access_type": "denied", "when": {"heading": rng.choice(["forward", "backward"])}}]
                elif roll < 0.18:
                    access = [{"access_type": "allowed", "when": {"using": ["at_destination"]}}]
                coords = [pt(i, j), pt(i + di, j + dj)]
                if rng.random() < 0.3:  # a bend, so geometry crosses cells away from the connectors
                    mx, my = (coords[0][0] + coords[1][0]) / 2, (coords[0][1] + coords[1][1]) / 2
                    coords = [coords[0], (mx + rng.uniform(-0.0015, 0.0015), my + rng.uniform(-0.0015, 0.0015)), coords[1]]
                rows.append(seg(f"s{tag}{i}_{j}", coords, [(a, 0), (b, 1)], cls=cls, name=f"R{tag}{j}", access=access))
    at = {}
    for r in rows:
        for c in r["connectors"]:
            at.setdefault(c["connector_id"], []).append(r["id"])
    for r in rng.sample(rows, 40):  # random single-hop bans at the segment's end connector, onto a touching segment
        conn = r["connectors"][1]["connector_id"]
        nxt = [x for x in at[conn] if x != r["id"]]
        if nxt:
            r["prohibited_transitions"] = [{"sequence": [{"connector_id": conn, "segment_id": rng.choice(nxt)}]}]
    return rows, pt


def test_many_tiles_random_pairs_match_oracle(tmp_path):
    rng = random.Random(11)
    rows, pt = grid_rows(rng)
    pqt = write_parquet(rows, tmp_path / "grid.parquet")
    g = build_graph(pqt, log=lambda *_: None)
    params = Params()
    out = tmp_path / "pkg"
    m = build_tiles(g, out, params=params, tile_target_edges=25, log=lambda *_: None)
    assert m["totals"]["tiles"] >= 6 and m["totals"]["ghost_arcs"] > 0 and m["totals"]["bans"] >= 10
    st = TileStore(out, verify="full")
    rep = check_build_parity(st, g, params)
    assert parity_ok(rep), rep
    model = CostModel(g, params)
    oracle = Router(g, model)
    router = TileRouter(st, params, cache_bytes=3 * max(t["bytes"] for t in st.tiles))
    checked = skipped_ties = unreachable = crossings = 0
    for _ in range(80):
        o = (33.0 + rng.uniform(0.0, 6 * 0.004), -0.018 + rng.uniform(0.0, 8 * 0.004))
        d = (33.0 + rng.uniform(0.0, 6 * 0.004), -0.018 + rng.uniform(0.0, 8 * 0.004))
        when = rng.choice([None, WHEN, datetime(2026, 11, 21, 12, 30, tzinfo=TZ)])
        traffic = when is not None
        try:
            so, sd = router.snap(*o), router.snap(*d)
        except SnapError:
            continue
        if so.tie or sd.tie:
            skipped_ties += 1
            continue
        try:
            osrc, odst = oracle.snap(*o), oracle.snap(*d)
            (path,) = oracle.search(osrc, odst, when, traffic=traffic, alternatives=0)
        except ValueError:
            with pytest.raises(SnapError):  # a failed trip is a failure on both sides, never a route
                router.search(so, sd, when, traffic)
            unreachable += 1
            continue
        times, turns = oracle.path_times(path)
        lens = g.length_m[path.edges] * traversed_fractions(len(path.edges), path.start_frac, path.end_frac)
        got = router.search(so, sd, when, traffic)
        assert got.cost == pytest.approx(path.cost, rel=1e-9, abs=1e-6)
        want_keys = [key_of(g, e) for e in path.edges]
        assert [e.key for e in got.edges] == want_keys
        assert got.distance_m == pytest.approx(float(lens.sum()), rel=1e-9)
        assert got.duration_s == pytest.approx(float((times + turns).sum()), rel=1e-9)
        crossings += got.tiles_touched > 1
        checked += 1
    assert checked >= 40 and crossings >= 20, (checked, crossings, skipped_ties, unreachable)
    assert router.cache.stats["evictions"] > 0  # the bounded cache really was exercised
    assert router.cache.stats["peak_bytes"] <= router.cache.max_bytes + 2 * max(t["bytes"] for t in st.tiles)
