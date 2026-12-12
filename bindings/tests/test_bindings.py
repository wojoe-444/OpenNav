"""Offline tests for the in-process bindings (#64): real Python -> Rust calls, checked against the
Python oracle's answers stored in native/fixtures/ and, when the engine's dependencies are
importable, against fixtures regenerated live from `opennav.engine` in this very process.

Runs through `opennav.accel`, i.e. the extension bundled in the installed `opennav` (or a standalone
`opennav_native` developer build). Every test skips cleanly if neither is installed.
"""
from __future__ import annotations

import importlib.util
import math
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import pytest

# The bundled opennav._native, else a standalone opennav_native developer build.
from opennav import accel as on

if not on.available():
    pytest.skip("no OpenNav Rust extension installed (see bindings/README.md)", allow_module_level=True)

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "native" / "fixtures"
NAMES = ["chain", "grid3x2", "grid8x6", "loop", "oneway"]
REL = 1e-9  # same tolerance as native/src/parity.rs


# --------------------------------------------------------------------------------------------
# A small reader for the fixture format (documented in native/src/fixture.rs), written
# independently of the Rust parser so the data reaches Rust only through the binding.

@dataclass
class Case:
    label: str
    src: list
    dst: list
    expect: tuple | None  # (cost, distance_m, duration_s, edges) or None for "no route"


@dataclass
class Scenario:
    name: str
    key: list
    edge_time: list
    arc_cost: list
    arc_real: list
    cases: list = field(default_factory=list)


@dataclass
class Fixture:
    name: str
    data_version: str
    lat: list
    lon: list
    tail: list
    head: list
    length: list
    arc_in: list
    arc_out: list
    scenarios: list


def _snap(tok: str) -> list:
    return [(int(e), float(f)) for e, f in (p.split(":") for p in tok.split(","))]


def parse_fixture(text: str) -> Fixture:
    rows = [line.split() for line in text.splitlines() if line.strip()]
    it = iter(rows)

    def want(kw):
        r = next(it)
        assert r[0] == kw, (kw, r)
        return r[1:]

    assert want("fixture") == ["1"]
    name = " ".join(want("name"))
    dv = " ".join(want("data_version"))
    lat, lon = [], []
    for _ in range(int(want("nodes")[0])):
        a, b = want("node")
        lat.append(float(a))
        lon.append(float(b))
    tail, head, length = [], [], []
    for _ in range(int(want("edges")[0])):
        t, h, m = want("edge")
        tail.append(int(t))
        head.append(int(h))
        length.append(float(m))
    arc_in, arc_out = [], []
    for _ in range(int(want("arcs")[0])):
        i, o = want("arc")
        arc_in.append(int(i))
        arc_out.append(int(o))
    scenarios = []
    for r in it:
        assert r[0] == "scenario", r
        sc = Scenario(r[1], want("key"), [float(x) for x in want("edge_time")],
                      [float(x) for x in want("arc_cost")], [float(x) for x in want("arc_real")])
        for q in it:
            if q[0] == "end":
                break
            assert q[0] == "query" and q[2] == "src" and q[4] == "dst", q
            if q[6] == "ok":
                exp = (float(q[7]), float(q[8]), float(q[9]), [int(e) for e in q[10].split(",")])
            else:
                assert q[6:] == ["err", "no_route"], q
                exp = None
            sc.cases.append(Case(q[1], _snap(q[3]), _snap(q[5]), exp))
        scenarios.append(sc)
    return Fixture(name, dv, lat, lon, tail, head, length, arc_in, arc_out, scenarios)


def load(name: str) -> Fixture:
    return parse_fixture((FIXTURES / f"{name}.txt").read_text())


def graph_of(fx: Fixture) -> "on.Graph":
    return on.Graph(fx.lat, fx.lon, fx.tail, fx.head, fx.length, fx.arc_in, fx.arc_out,
                    data_version=fx.data_version)


def router_of(g, sc: Scenario, tiles=None) -> "on.Router":
    profile, profile_hash, time_key, params_key = sc.key
    return on.Router(g, sc.edge_time, sc.arc_cost, sc.arc_real, tiles=tiles, profile=profile,
                     profile_hash=profile_hash, time_key=time_key, params_key=params_key)


def close(a: float, b: float) -> bool:
    return abs(a - b) <= REL * max(abs(a), abs(b), 1.0)


def tile_sets(fx: Fixture) -> dict:
    """Edge-to-tile assignments; any assignment must give the oracle's answer."""
    n = len(fx.tail)
    return {
        "exact": None,
        "per-edge": list(range(n)),
        "halves": [0 if e < n // 2 else 1 for e in range(n)],
        "scatter3": [(e * 7 + 3) % 3 for e in range(n)],
        "by-tail": list(fx.tail),
    }


def judge(r: "on.Router", case: Case, got) -> str:
    """'identical', 'tie' or 'no-route'; raises AssertionError on any disagreement."""
    if case.expect is None:
        assert got is None, f"{case.label}: oracle has no route, binding found {got!r}"
        return "no-route"
    cost, dist, dur, edges = case.expect
    assert got is not None, f"{case.label}: oracle found a route, binding found none"
    assert close(got.cost, cost), f"{case.label}: cost {got.cost} != oracle {cost}"
    if list(got.edges) == edges:
        assert close(got.distance_m, dist), f"{case.label}: distance {got.distance_m} != {dist}"
        assert close(got.duration_s, dur), f"{case.label}: duration {got.duration_s} != {dur}"
        return "identical"
    # Equal-cost tie: both paths must be legal and re-cost to the optimum (as native/src/parity.rs).
    mine = r.path_cost(case.src, case.dst, got.edges)
    theirs = r.path_cost(case.src, case.dst, edges)
    assert mine is not None and theirs is not None and close(mine, cost) and close(theirs, cost), (
        f"{case.label}: path {list(got.edges)} vs oracle {edges}, recost {mine} / {theirs} vs {cost}")
    return "tie"


def run_parity(fx: Fixture) -> dict:
    g = graph_of(fx)
    counts = {"identical": 0, "tie": 0, "no-route": 0, "hierarchical": 0, "shortcuts": 0}
    for tiles_name, tiles in tile_sets(fx).items():
        for sc in fx.scenarios:
            r = router_of(g, sc, tiles)
            assert r.has_overlay == (tiles is not None)
            # one call per case ...
            singles = []
            for case in sc.cases:
                try:
                    got = r.route(case.src, case.dst)
                except on.NoRouteError:
                    got = None
                counts[judge(r, case, got)] += 1
                singles.append(got)
                if got is not None:
                    if tiles is None:
                        assert (got.method, got.fallback) == ("exact", "no-overlay")
                    else:
                        assert got.method == "hierarchical", f"{tiles_name}: fell back ({got.fallback})"
                        counts["hierarchical"] += 1
                        counts["shortcuts"] += got.shortcuts_used
            # ... and the same cases as one batch: identical answers, same order.
            batch = r.route_many([(c.src, c.dst) for c in sc.cases])
            assert len(batch) == len(singles)
            for a, b in zip(singles, batch):
                assert (a is None) == (b is None)
                if a is not None:
                    assert (a.cost, list(a.edges), a.distance_m, a.duration_s) == (
                        b.cost, list(b.edges), b.distance_m, b.duration_s)
    return counts


# --------------------------------------------------------------------------------------------
# Parity against the stored oracle answers.

@pytest.mark.parametrize("name", NAMES)
def test_stored_fixture_parity(name):
    counts = run_parity(load(name))
    assert counts["identical"] > 0
    print(name, counts)
    if name in ("grid3x2", "grid8x6", "loop"):
        assert counts["shortcuts"] > 0, "shortcuts were never exercised"
    if name == "oneway":
        assert counts["no-route"] > 0


def test_every_fixture_is_covered():
    assert sorted(p.stem for p in FIXTURES.glob("*.txt")) == NAMES


# --------------------------------------------------------------------------------------------
# Parity against the live Python engine, regenerated in-process (no files written).

def _exporter():
    for mod in ("numpy", "scipy", "pyarrow", "shapely"):
        if importlib.util.find_spec(mod) is None:
            pytest.skip(f"live oracle needs {mod}")
    path = ROOT / "native" / "tools" / "export_fixtures.py"
    spec = importlib.util.spec_from_file_location("_opennav_export_fixtures", path)
    module = importlib.util.module_from_spec(spec)
    before = sys.dont_write_bytecode
    try:
        spec.loader.exec_module(module)  # sets dont_write_bytecode and adds ROOT to sys.path
    finally:
        sys.dont_write_bytecode = before
    return module


@pytest.mark.parametrize("name", ["grid3x2", "loop", "oneway"])
def test_live_engine_parity(name):
    text = _exporter().export_fixture(name)
    fx = parse_fixture(text)
    counts = run_parity(fx)
    assert counts["identical"] > 0


# --------------------------------------------------------------------------------------------
# API behaviour, errors and safety.

@pytest.fixture(scope="module")
def grid():
    fx = load("grid8x6")
    return fx, graph_of(fx)


def test_graph_properties(grid):
    fx, g = grid
    assert (g.n_nodes, g.n_edges, g.n_arcs) == (len(fx.lat), len(fx.tail), len(fx.arc_in))
    assert g.data_version == fx.data_version
    assert "Graph(" in repr(g)


def test_numpy_columns_are_accepted(grid):
    np = pytest.importorskip("numpy")
    fx, g = grid
    sc = fx.scenarios[0]
    g2 = on.Graph(np.array(fx.lat), np.array(fx.lon), np.array(fx.tail, dtype=np.int64),
                  np.array(fx.head, dtype=np.int32), np.array(fx.length),
                  np.array(fx.arc_in), np.array(fx.arc_out))
    r1 = router_of(g, sc)
    r2 = on.Router(g2, np.array(sc.edge_time), np.array(sc.arc_cost), np.array(sc.arc_real))
    case = next(c for c in sc.cases if c.expect)
    a, b = r1.route(case.src, case.dst), r2.route(case.src, case.dst)
    assert (a.cost, list(a.edges), a.duration_s) == (b.cost, list(b.edges), b.duration_s)


@pytest.mark.parametrize("bad", [
    dict(tail=[0, 99]),             # node out of range
    dict(length_m=[1.0, -1.0]),     # negative length
    dict(length_m=[1.0, math.nan]),
    dict(node_lat=[math.inf, 0.0, 0.0]),
    dict(arc_in=[1], arc_out=[0]),  # 1 ends at node 2, 0 starts at node 0: no shared node
    dict(head=[1]),                 # column lengths disagree
    dict(tail=[0, -1]),             # negative id cannot become u32
])
def test_bad_graph_is_a_value_error(bad):
    cols = dict(node_lat=[0.0, 0.0, 0.0], node_lon=[0.0, 0.001, 0.002], tail=[0, 1], head=[1, 2],
                length_m=[1.0, 1.0], arc_in=[0], arc_out=[1])
    cols.update(bad)
    with pytest.raises((ValueError, OverflowError, TypeError)):
        on.Graph(**cols)


def test_bad_weights_and_tiles_are_value_errors(grid):
    fx, g = grid
    sc = fx.scenarios[0]
    with pytest.raises(ValueError):
        on.Router(g, sc.edge_time[:-1], sc.arc_cost, sc.arc_real)
    with pytest.raises(ValueError):
        on.Router(g, [-1.0] + sc.edge_time[1:], sc.arc_cost, sc.arc_real)
    with pytest.raises(ValueError):
        on.Router(g, sc.edge_time, [math.nan] + sc.arc_cost[1:], sc.arc_real)
    with pytest.raises(ValueError):
        on.Router(g, sc.edge_time, sc.arc_cost, sc.arc_real, tiles=[0])
    with pytest.raises(TypeError):
        on.Router(g, "not numbers", sc.arc_cost, sc.arc_real)


def test_blocked_turn_is_honoured():
    # 0:(0->1) then either 1:(1->2) directly or 2:(1->3),3:(3->2). Blocking 0->1 forces the detour.
    g = on.Graph([0, 0, 0, 0.001], [0, 0.001, 0.002, 0.0015], [0, 1, 1, 3], [1, 2, 3, 2],
                 [100.0, 100.0, 80.0, 80.0], [0, 0, 2], [1, 2, 3])
    free = on.Router(g, [10.0, 10.0, 40.0, 40.0], [11.0, 41.0, 40.0], [1.0, 1.0, 0.0])
    blocked = on.Router(g, [10.0, 10.0, 40.0, 40.0], [math.inf, 41.0, 40.0], [1.0, 1.0, 0.0])
    src, dst = [(0, 0.0)], [(1, 1.0), (3, 1.0)]
    assert list(free.route(src, dst).edges) == [0, 1]
    assert list(blocked.route(src, dst).edges) == [0, 2, 3]
    with pytest.raises(on.NoRouteError):
        blocked.route(src, [(1, 1.0)])


@pytest.mark.parametrize("src", [[], [(10_000, 0.5)], [(0, -0.01)], [(0, 1.01)], [(0, math.nan)]])
def test_bad_snaps_are_value_errors(grid, src):
    fx, g = grid
    r = router_of(g, fx.scenarios[0])
    with pytest.raises(ValueError):
        r.route(src, [(0, 0.5)])
    with pytest.raises(ValueError, match="pair 1"):
        r.route_many([([(0, 0.1)], [(0, 0.5)]), (src, [(0, 0.5)])])


def test_no_route_is_a_lookup_error():
    fx = load("oneway")
    sc = fx.scenarios[0]
    case = next(c for c in sc.cases if c.expect is None)
    r = router_of(graph_of(fx), sc)
    with pytest.raises(LookupError):
        r.route(case.src, case.dst)
    with pytest.raises(on.NoRouteError, match="no route"):
        r.route(case.src, case.dst)
    assert r.route_many([(case.src, case.dst)]) == [None]


def test_fraction_slack_matches_the_existing_bridge(grid):
    fx, g = grid
    r = router_of(g, fx.scenarios[0])
    ok = 1.0 + on.FRACTION_SLACK
    assert on.FRACTION_SLACK == pytest.approx(8 * sys.float_info.epsilon)
    r.route([(0, 0.0)], [(0, ok)])
    with pytest.raises(ValueError):
        r.route([(0, 0.0)], [(0, ok + 1e-12)])


def test_concurrent_queries_share_one_router(grid):
    fx, g = grid
    sc = fx.scenarios[0]
    r = router_of(g, sc, tiles=tile_sets(fx)["by-tail"])
    cases = [c for c in sc.cases if c.expect]
    expected = [r.route(c.src, c.dst).cost for c in cases]

    def work(i):
        c = cases[i % len(cases)]
        return i, r.route(c.src, c.dst).cost

    with ThreadPoolExecutor(max_workers=4) as pool:
        for i, cost in pool.map(work, range(len(cases) * 8)):
            assert cost == expected[i % len(cases)]


def test_route_objects_are_read_only(grid):
    fx, g = grid
    sc = fx.scenarios[0]
    c = next(c for c in sc.cases if c.expect)
    route = router_of(g, sc).route(c.src, c.dst)
    with pytest.raises(AttributeError):
        route.cost = 0.0
    assert "Route(" in repr(route) and isinstance(route.settled, int)
