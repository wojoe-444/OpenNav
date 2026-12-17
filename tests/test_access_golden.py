"""Golden tests that pin today's car behaviour (docs/national-tiles.md 3.6, work plan step 1).

They freeze, as digests computed with the code at the commit that introduced them:

* `car_access` over a deterministic synthetic corpus that covers every branch (rule order, `vehicle`
  ignored, `during` on deny, `designated`, mixed mode lists, `between`, `heading`, empty lists);
* prohibited transitions (single hop only, `during` dropped, non-car mode dropped, `vehicle`-conditioned
  bans applied to cars, `heading` / `final_heading`, unknown to-segment, a ban onto a car-denied edge);
* `build_graph` on a synthetic network (every array, names, signs, bans, meta);
* `Router.snap` and `Router.search` on a generated grid (edge keys, fractions, costs).

A digest change means car behaviour changed. That is only acceptable as a new, versioned profile
(design 3.3, R7), never as a side effect of refactoring.

The Atlanta golden (`test_atlanta_golden`) is opt-in: set OPENNAV_ATLANTA_GOLDEN=1 with the local Atlanta
segments present. It is skipped when the parquet is not the one the digests were frozen on.
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import struct
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from opennav.engine.graph import build_graph, car_access
from opennav.engine.profile import CostModel, Params
from opennav.engine.search import Router


# --------------------------------------------------------------------------- digests (also used by scripts)
FIELDS = ["node_lat", "node_lon", "src", "dst", "length_m", "cls", "flags", "speed_limit_kph", "name_idx",
          "ref_idx", "seg_idx", "piece_idx", "forward", "geom_off", "geom", "bearing_start", "bearing_end"]


ROUNDED = {"length_m", "bearing_start", "bearing_end"}  # libm results: last-bit differences across platforms


def graph_digest(g, portable: bool = False) -> str:
    """Exact digest of every array and table of a RoadGraph. `portable=True` rounds the computed float
    columns (haversine lengths, bearings) to 1e-6 so a frozen value holds on every OS; exact digests are
    for comparisons on one machine (views vs oracles, the Atlanta golden frozen on Windows)."""
    h = hashlib.sha256()
    for f in FIELDS:
        a = np.asarray(getattr(g, f))
        if portable and f in ROUNDED:
            a = np.round(a, 6)
        a = np.ascontiguousarray(a)
        h.update(f"{f}:{a.dtype.str}:{a.shape}".encode())
        h.update(a.tobytes())
    h.update(json.dumps([g.names, g.refs, g.seg_ids], ensure_ascii=False).encode())
    h.update(json.dumps(sorted([int(a), int(b), t] for (a, b), t in g.signs.items()), ensure_ascii=False).encode())
    h.update(json.dumps(sorted([int(a), int(b)] for a, b in g.banned)).encode())
    h.update(json.dumps(g.meta, sort_keys=True).encode())
    return h.hexdigest()


def jdigest(obj) -> str:
    return hashlib.sha256(json.dumps(obj).encode()).hexdigest()


def ekey(g, e):
    return [g.seg_ids[g.seg_idx[e]], int(g.piece_idx[e]), bool(g.forward[e])]


def banned_keys(g):
    return sorted([ekey(g, a), ekey(g, b)] for a, b in g.banned)


# --------------------------------------------------------------------------- synthetic access corpus
ACCESS = ["denied", "allowed", "designated"]
BETWEEN = [None, [0.0, 0.4], [0.3, 0.7], [0.5, 0.5]]
HEADING = [None, "forward", "backward"]
MODE = [None, [], ["car"], ["hgv"], ["foot", "bicycle"], ["hgv", "motor_vehicle"], ["vehicle"], ["bus"]]
USING = [None, ["at_destination"], ["to_deliver"], ["as_customer", "to_farm"], ["other"]]
RECOGNIZED = [None, ["as_private"], ["as_student"]]
DURING = [None, "Mo-Fr 07:00-09:00"]
VEHICLE = [None, [{"dimension": "height", "comparison": "greater_than", "value": 3.0, "unit": "m"}],
           [{"dimension": "weight", "comparison": "greater_than", "value": 10, "unit": "st"}]]


def make_rule(rng: random.Random) -> dict:
    when = {}
    for key, opts, p in (("heading", HEADING, 0.3), ("mode", MODE, 0.4), ("using", USING, 0.2),
                         ("recognized", RECOGNIZED, 0.2), ("during", DURING, 0.1), ("vehicle", VEHICLE, 0.15)):
        x = rng.random()
        if x < p:
            when[key] = rng.choice(opts[1:])
        elif x < p + 0.05:
            when[key] = None  # an explicit null
    r = {"access_type": rng.choice(ACCESS), "when": when if (when or rng.random() < 0.5) else None}
    if rng.random() < 0.4:
        r["between"] = rng.choice(BETWEEN)
    return r


def access_corpus(n_lists: int = 6000, seed: int = 56):
    """Deterministic list of (rules, frac, direction). Each rule list has 0-4 rules, so order effects
    (a later rule overwriting an earlier one) are exercised."""
    rng = random.Random(seed)
    out = []
    for _ in range(n_lists):
        rules = [make_rule(rng) for _ in range(rng.randrange(0, 5))]
        for frac in (0.2, 0.5):
            for d in ("forward", "backward"):
                out.append((rules, frac, d))
    return out


# today's semantics, readable: every branch of car_access
CASES = [
    ([], (True, 0)),
    (None, (True, 0)),
    ([{"access_type": "denied", "when": None}], (False, 0)),
    ([{"access_type": "denied", "when": {"mode": ["hgv"]}}], (True, 0)),               # non-car mode ignored
    ([{"access_type": "denied", "when": {"mode": ["hgv", "car"]}}], (False, 0)),       # mixed list names a car mode
    ([{"access_type": "denied", "when": {"mode": []}}], (False, 0)),                   # empty list = no mode
    ([{"access_type": "denied", "when": {"vehicle": VEHICLE[1]}}], (True, 0)),         # vehicle ignored for cars
    ([{"access_type": "denied", "when": {"during": "Mo 08:00-09:00"}}], (True, 8)),    # F_TIMED, stays allowed
    ([{"access_type": "denied", "when": {"heading": "backward"}}], (True, 0)),         # evaluated forward
    ([{"access_type": "denied", "between": [0.0, 0.4]}], (True, 0)),                   # frac 0.5 not covered
    ([{"access_type": "denied", "between": [0.5, 0.5]}], (False, 0)),                  # inclusive bounds
    ([{"access_type": "denied", "when": {"using": ["at_destination"]}}], (True, 0)),   # conditional deny ignored
    ([{"access_type": "allowed", "when": {"recognized": ["as_private"]}}], (True, 2)),  # F_RESTRICTED
    ([{"access_type": "designated", "when": {"using": ["to_deliver"]}}], (True, 2)),
    ([{"access_type": "allowed", "when": {"using": ["other"]}}], (True, 0)),
    ([{"access_type": "denied", "when": None},
      {"access_type": "allowed", "when": {"mode": ["car"]}}], (True, 0)),                # later allow wins
    ([{"access_type": "allowed", "when": {"mode": ["car"]}},
      {"access_type": "denied", "when": None}], (False, 0)),                             # order inverted
    ([{"access_type": "denied", "when": None},
      {"access_type": "allowed", "when": None}], (False, 0)),                            # mode-less allow does not re-allow
    ([{"access_type": "denied", "when": None},
      {"access_type": "designated", "when": {"recognized": ["as_permitted"]}}], (True, 2)),  # restricted re-allows
    ([{"access_type": "denied", "when": None},
      {"access_type": "allowed", "when": {"mode": ["motor_vehicle"], "vehicle": VEHICLE[2]}}], (False, 0)),
]


@pytest.mark.parametrize("rules,want", CASES)
def test_car_access_branches(rules, want):
    assert car_access(rules, 0.5, "forward") == want


# Frozen at the commit that added this file (base c212efd); see module docstring.
CORPUS_DIGEST = "e36c13e64e98dd9e42d8e23f153206a5fdcbe3b96f6828dd5b99a2d949fafe47"
CORPUS_COUNTS = [24000, 20180, 3451, 873]  # evaluations, allowed, F_RESTRICTED, F_TIMED


def corpus_outputs():
    return [list(car_access(rules, frac, d)) for rules, frac, d in access_corpus()]


def test_car_access_corpus_is_pinned():
    out = corpus_outputs()
    counts = [len(out), sum(1 for a, _ in out if a), sum(1 for _, f in out if f & 2), sum(1 for _, f in out if f & 8)]
    assert counts == CORPUS_COUNTS
    assert jdigest(out) == CORPUS_DIGEST


# --------------------------------------------------------------------------- networks
def wkb(coords):
    return struct.pack("<BII", 1, 2, len(coords)) + b"".join(struct.pack("<dd", x, y) for x, y in coords)


def seg(id_, coords, conns, cls="residential", name=None, access=None, bans=None, dests=None, routes=None,
        speed=None, subclass=None):
    return {
        "id": id_, "names": {"primary": name} if name else None, "class": cls, "subclass": subclass,
        "connectors": [{"connector_id": c, "at": a} for c, a in conns], "road_flags": None,
        "access_restrictions": access, "speed_limits": speed, "prohibited_transitions": bans,
        "routes": routes, "destinations": dests, "geometry": wkb(coords),
    }


S = 0.002


def ban(conn, to_seg, **when_or_more):
    final = when_or_more.pop("final_heading", None)
    extra = when_or_more.pop("sequence", None)
    pt = {"sequence": extra or [{"connector_id": conn, "segment_id": to_seg}],
          "when": when_or_more or None}
    if final:
        pt["final_heading"] = final
    return pt


def ban_rows():
    """A star: centre O with arms N, E, S, W (two-way), each arm also carries a ban variant."""
    P = {"O": (0, 0), "N": (0, S), "E": (S, 0), "S": (0, -S), "W": (-S, 0), "NE": (S, S)}
    two = lambda a, b: ([P[a], P[b]], [(a, 0), (b, 1)])  # noqa: E731
    hgt = VEHICLE[1]
    rows = [
        # from N into O: plain single-hop ban onto OE (heading: travelling backward along NO = N->O? NO is
        # digitised N->O so forward == towards O)
        seg("NO", *two("N", "O"), bans=[ban("O", "OE", heading="forward"),            # applies
                                         ban("O", "OS", during="Mo 07:00-09:00"),       # dropped: during
                                         ban("O", "OW", mode=["hgv"])]),                # dropped: non-car mode
        seg("EO", *two("E", "O"), bans=[ban("O", "OS", vehicle=hgt),                   # applies to cars (quirk)
                                         ban("O", "ON", mode=["car", "hgv"]),           # applies
                                         ban("O", "OW", sequence=[{"connector_id": "O", "segment_id": "OW"},
                                                                  {"connector_id": "W", "segment_id": "WX"}])]),
        seg("SO", *two("S", "O"), bans=[ban("O", "OW", final_heading="backward"),      # OW forward leaves O: no ban
                                         ban("O", "OE", final_heading="forward"),       # applies
                                         ban("O", "MISSING")]),                         # unknown to-segment
        seg("WO", *two("W", "O"), bans=[ban("O", "ON", heading="backward"),            # heading excludes W->O
                                         ban("O", "DENIED")]),                          # onto a car-denied edge
        seg("OE", *two("O", "E")), seg("OS", *two("O", "S")), seg("OW", *two("O", "W")), seg("ON", *two("O", "N")),
        seg("WX", [P["W"], (-2 * S, 0)], [("W", 0), ("X", 1)]),
        seg("DENIED", *two("O", "NE"), access=[{"access_type": "denied", "when": None}]),
        seg("NNE", *two("N", "NE")),
    ]
    return rows


def write(rows, path):
    pq.write_table(pa.Table.from_pylist(rows), path)
    return path


def test_prohibited_transitions_are_pinned(tmp_path):
    g = build_graph(write(ban_rows(), tmp_path / "s.parquet"), log=lambda *_: None)
    got = [[a[0], a[2], b[0], b[2]] for a, b in banned_keys(g)]
    assert got == [
        ["EO", True, "ON", True],
        ["EO", True, "OS", True],     # vehicle-conditioned ban applied to cars (design R7)
        ["NO", True, "OE", True],
        ["SO", True, "OE", True],
    ]
    # and the router really drops those arcs, keeps the others
    r = Router(g, CostModel(g, Params()))
    arcs = {(tuple(ekey(g, a)), tuple(ekey(g, b))) for a, b in zip(r.t_in.tolist(), r.t_out.tolist())}
    assert (("NO", 0, True), ("OE", 0, True)) not in arcs
    assert (("NO", 0, True), ("OS", 0, True)) in arcs        # during ban dropped
    assert (("NO", 0, True), ("OW", 0, True)) in arcs        # hgv-only ban dropped
    assert (("EO", 0, True), ("OW", 0, True)) in arcs        # multi-hop ban dropped
    assert (("SO", 0, True), ("OW", 0, True)) in arcs        # final_heading mismatch
    assert (("WO", 0, True), ("ON", 0, True)) in arcs        # heading mismatch
    assert not any(k[0] == "DENIED" for k, _ in arcs) and not any(k[0] == "DENIED" for _, k in arcs)


def grid_rows(rng, nx=8, ny=6, step=0.004):
    """A generated town: two-way grid, random one-ways, gates, a car-denied hgv road, bans, primaries."""
    rows = []
    nid = lambda i, j: f"n{i}_{j}"  # noqa: E731
    pt = lambda i, j: (-84.4 + i * step + 0.0003 * ((i * 7 + j * 3) % 5), 33.7 + j * step)  # noqa: E731
    for i in range(nx):
        for j in range(ny):
            for di, dj in ((1, 0), (0, 1)):
                a, b = (i, j), (i + di, j + dj)
                if b[0] >= nx or b[1] >= ny:
                    continue
                sid = f"s{i}_{j}_{di}"
                acc, cls, bans = None, "residential", None
                x = rng.random()
                if x < 0.12:
                    acc = [{"access_type": "denied", "when": {"heading": rng.choice(["forward", "backward"])}}]
                elif x < 0.17:
                    acc = [{"access_type": "allowed", "when": {"recognized": ["as_private"]}}]
                elif x < 0.20:
                    acc = [{"access_type": "denied", "when": {"mode": ["car"]}},
                           {"access_type": "allowed", "when": {"mode": ["hgv"]}}]
                if j == 2 and di == 1:
                    cls = "primary"
                if rng.random() < 0.15 and b[0] + 1 < nx and di == 1:
                    bans = [{"sequence": [{"connector_id": nid(*b), "segment_id": f"s{b[0]}_{b[1]}_0"}],
                             "when": {"heading": "forward"}}]
                mid = ((pt(*a)[0] + pt(*b)[0]) / 2 + 0.0002 * rng.random(), (pt(*a)[1] + pt(*b)[1]) / 2)
                rows.append(seg(sid, [pt(*a), mid, pt(*b)], [(nid(*a), 0), (nid(*b), 1)], cls=cls,
                                name=f"Road {i}{j}{di}", access=acc, bans=bans,
                                speed=[{"max_speed": {"value": 35 + 10 * (cls == "primary"), "unit": "mph"}}]))
    return rows


@pytest.fixture(scope="module")
def town(tmp_path_factory):
    d = tmp_path_factory.mktemp("town")
    g = build_graph(write(grid_rows(random.Random(7)), d / "s.parquet"), log=lambda *_: None)
    return g, Router(g, CostModel(g, Params()))


# portable. Graph build 2 (G2, node coordinates from the smallest piece end) only added meta["graph_build"] here:
# with the old meta this corpus still gives 97e87756... (no connector of it has two different coordinates).
GRAPH_DIGEST = "8e311c159ef98994639913e7a143ed12c15c3838e81371db37800bc6b2a1d05c"
SNAP_DIGEST = "4b4739ab24f17c4476fe65c399953c3195dafb13c768f8615687bfce5da76426"
SEARCH_DIGEST = "dc947afeab890bd8b1d37e53bc10d10b294ee2e6fe23e28da301f9ffb0bb1387"


def test_build_graph_is_pinned(town):
    g, _ = town
    assert (g.n_nodes, g.n_edges, len(g.banned)) == (48, 151, 3)
    assert graph_digest(g, portable=True) == GRAPH_DIGEST


def snap_points():
    rng = random.Random(11)
    return [(33.7 + rng.uniform(-0.001, 0.021), -84.4 + rng.uniform(-0.001, 0.029)) for _ in range(60)]


def snap_outputs(g, r):
    out = []
    for lat, lon in snap_points():
        s = r.snap(lat, lon)
        out.append([round(s.dist_m, 4), round(s.lat, 9), round(s.lon, 9),
                    sorted([ekey(g, e), round(f, 6)] for e, f in s.edges)])
    return out


def test_snap_is_pinned(town):
    assert jdigest(snap_outputs(*town)) == SNAP_DIGEST


def search_outputs(g, r):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    when = datetime(2026, 11, 18, 8, 0, tzinfo=ZoneInfo("America/New_York"))
    pts = snap_points()
    out = []
    for i in range(0, 40, 2):
        src, dst = r.snap(*pts[i]), r.snap(*pts[i + 1])
        for traffic in (False, True):
            try:
                (p,) = r.search(src, dst, when, traffic=traffic, alternatives=0)
            except ValueError as e:
                out.append(str(e))
                continue
            out.append([[ekey(g, e) for e in p.edges], round(p.cost, 3), round(p.start_frac, 6), round(p.end_frac, 6)])
    return out


def test_search_is_pinned(town):
    assert jdigest(search_outputs(*town)) == SEARCH_DIGEST


# --------------------------------------------------------------------------- Atlanta (opt-in)
ATLANTA = {  # frozen with the code at c212efd on the local Atlanta segments (357,000 rows)
    "parquet_sha256": "9920b7a2ba255e2d79fa8f753d7811680635148121176e1174a68dce60a15be0",
    "pieces": 1083348, "allowed": 1010903,
    "access_digest": "866e155e6b56ba231599498e14c79ee530142a9af7e635c1ddbd3271e7859b8c",
    "edges": 1010903, "bans": 4209,
    # graph build 2 (node coordinates from the smallest piece end); graph build 1 at c212efd was 10c9107f...
    "graph_digest": "62ea326a6be85d3f11782bea34940ceec04d04e04fec228097621c3a6bf83201",
    "banned_digest": "3b9833fd6668f7193f839d1506d5b356b594b472e0e2b8030e06f9dc52d23006",
}


def piece_directions(seg_path):
    """(segment id, piece, direction, rules, mid) for every directed piece `build_graph` evaluates,
    in build order (same enumeration and skips as build_graph)."""
    from opennav.engine import graph as G
    rows = pq.read_table(seg_path, columns=["id", "class", "connectors", "access_restrictions", "geometry"]).to_pylist()
    for r in rows:
        if r["class"] not in G.CLASS_CODE:
            continue
        conns = r["connectors"] or []
        if len(conns) < 2:
            continue
        try:
            coords = G._wkb_linestring(r["geometry"])
        except ValueError:
            continue
        if len(coords) < 2:
            continue
        seglen = G.haversine(coords[:-1, 1], coords[:-1, 0], coords[1:, 1], coords[1:, 0])
        cum = np.concatenate([[0.0], np.cumsum(seglen)])
        conns = sorted(conns, key=lambda x: x["at"])
        fracs = [float(x["at"]) for x in conns]
        for pi, piece in enumerate(G._split_line(coords, cum, fracs)):
            if conns[pi]["connector_id"] == conns[pi + 1]["connector_id"]:
                continue
            if float(G.haversine(piece[:-1, 1], piece[:-1, 0], piece[1:, 1], piece[1:, 0]).sum()) <= 0.01:
                continue
            mid = 0.5 * (fracs[pi] + fracs[pi + 1])
            for d in ("forward", "backward"):
                yield r["id"], pi, d, r["access_restrictions"], mid


def _atlanta_segments() -> Path:
    from opennav.data.regions import region_dir
    return region_dir("atlanta") / "segments.parquet"


@pytest.mark.skipif(os.environ.get("OPENNAV_ATLANTA_GOLDEN") != "1", reason="opt-in: OPENNAV_ATLANTA_GOLDEN=1")
def test_atlanta_golden():
    seg_path = _atlanta_segments()
    if not seg_path.is_file():
        pytest.skip("Atlanta segments not present (opennav data build --region atlanta)")
    if hashlib.sha256(seg_path.read_bytes()).hexdigest() != ATLANTA["parquet_sha256"]:
        pytest.skip("local Atlanta segments differ from the parquet the golden digests were frozen on")
    res = [[sid, pi, d, *car_access(rules, mid, d)] for sid, pi, d, rules, mid in piece_directions(seg_path)]
    assert (len(res), sum(1 for x in res if x[3])) == (ATLANTA["pieces"], ATLANTA["allowed"])
    assert jdigest(res) == ATLANTA["access_digest"]
    del res
    g = build_graph(seg_path, log=lambda *_: None)
    assert (g.n_edges, len(g.banned)) == (ATLANTA["edges"], ATLANTA["bans"])
    assert graph_digest(g) == ATLANTA["graph_digest"]
    assert jdigest(banned_keys(g)) == ATLANTA["banned_digest"]
