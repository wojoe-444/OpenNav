"""Export parity fixtures for the native shortcut prototype (#58) from the Python oracle (#55).

Read-only with respect to `opennav`: it imports the production engine and the test helpers, builds
small synthetic Overture-shaped networks, and writes `native/fixtures/*.txt`. Nothing under
`opennav/` or `tests/` is modified, and no bytecode is written (`sys.dont_write_bytecode`).

Each fixture holds
  * the line graph the engine searches (edges, turn arcs),
  * one or more *scenarios* = (profile, time key, params) with the exact weights the engine used:
    `edge_time`, `arc_cost` (routing cost = turn routing cost + out-edge time, i.e. `Router.arc_w`)
    and `arc_real` (real turn seconds, `turn_costs(routing=False)`),
  * queries with the snaps (edge:fraction) the engine produced and its answer: routing cost, the
    `route_summary` distance and ETA, and the edge path.

Usage (from the repository root):
    python native/tools/export_fixtures.py            # (re)write native/fixtures/*.txt
    python native/tools/export_fixtures.py --check    # regenerate in memory, fail if files differ
"""
from __future__ import annotations

import argparse
import dataclasses
import hashlib
import itertools
import json
import math
import random
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
NATIVE = HERE.parent
ROOT = NATIVE.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import numpy as np  # noqa: E402

from test_engine import ONE_WAY, S, _graph, _lerp, _zigzag, network, seg  # noqa: E402
from opennav.engine.profile import CostModel, Params  # noqa: E402
from opennav.engine.search import Router, traversed_fractions  # noqa: E402
from opennav.engine.summary import route_summary  # noqa: E402

FIXTURES = NATIVE / "fixtures"
EST = timezone(timedelta(hours=-5))
WHEN = {
    "am": datetime(2026, 11, 18, 8, 15, tzinfo=EST),    # Wednesday AM peak
    "sun": datetime(2026, 11, 22, 3, 0, tzinfo=EST),    # Sunday night
    "pm": datetime(2026, 11, 18, 17, 30, tzinfo=EST),   # Wednesday PM peak
}
SLOW = Params(turn_left_s=40.0, signal_delay_s=40.0, restricted_penalty_s=200.0)

# (scenario name, profile id@version, Params, WHEN key or None for free flow)
SCENARIOS = [
    ("am", "car@1", Params(), "am"),
    ("sun", "car@1", Params(), "sun"),
    ("pm", "car@1", Params(), "pm"),
    ("free", "car@1", Params(), None),
    ("am-slow", "car-slow@1", SLOW, "am"),
]


def _synthetic_factor(self, when):
    """Same idea as the `traffic` fixture in tests/test_summary.py: differs by edge and by hour, so
    weights that are wrong would show."""
    scale = 1.0 + 0.5 * (when.hour % 12) / 12.0
    return scale * (1.0 + 0.15 * (np.arange(self.g.n_edges) % 7))


def _h16(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _f(x) -> str:
    x = float(x)
    if not math.isfinite(x):
        raise ValueError("fixtures hold finite numbers only")
    return repr(x)


def _frac_list(pairs) -> str:
    return ",".join(f"{int(e)}:{_f(f)}" for e, f in pairs)


# ---- graph builders (the same shapes tests/test_summary.py uses, plus a larger jittered grid)

def build_grid3x2(tmp):
    g = network(tmp)
    o, d = (0.9 * S, 0.1 * S), (0.1 * S, 1.9 * S)
    q = [("tests-od", o, d), ("tests-od-rev", d, o), ("same-point", (0.1 * S, 0.5 * S), (0.1 * S, 0.5 * S)),
         ("short-hop", (0.1 * S, 0.5 * S), (0.1 * S, 0.9 * S)), ("short-hop-rev", (0.1 * S, 0.9 * S), (0.1 * S, 0.5 * S))]
    rng = random.Random(3)
    for i in range(14):
        q.append((f"rand{i:02d}", (rng.uniform(-0.1, 1.1) * S, rng.uniform(-0.1, 2.1) * S),
                  (rng.uniform(-0.1, 1.1) * S, rng.uniform(-0.1, 2.1) * S)))
    return g, q


def build_loop(tmp):
    P = {"P": (0, 0), "Q": (S, 0), "R": (S / 2, S)}
    g = _graph(tmp, [
        seg("PQ", [P["P"], P["Q"]], [("P", 0), ("Q", 1)], access=ONE_WAY),
        seg("QR", [P["Q"], P["R"]], [("Q", 0), ("R", 1)], access=ONE_WAY),
        seg("RP", [P["R"], P["P"]], [("R", 0), ("P", 1)], access=ONE_WAY),
    ])
    # the trip that has to drive PQ twice (start/end on the same one-way edge, end behind start)
    q = [("repeat-edge", (0.0, 0.8 * S), (0.0, 0.3 * S)), ("direct", (0.0, 0.3 * S), (0.0, 0.8 * S)),
         ("round-trip", (0.0, 0.5 * S), (S / 2, 0.2 * S))]
    return g, q


def build_chain(tmp):
    one = _zigzag(0.0, 0.0, 5, 0.002, 0.001)
    two = [one[-1], (one[-1][0], 0.006)]
    three = [two[-1]] + [(two[-1][0] + 0.003 * (k + 1), 0.006 + (0.002 if k % 2 == 0 else 0.0)) for k in range(4)]
    g = _graph(tmp, [
        seg("ONE", one, [("A", 0), ("B", 1)], name="Curve Road"),
        seg("TWO", two, [("B", 0), ("C", 1)], name="Mid Street"),
        seg("THREE", three, [("C", 0), ("D", 1)], name="End Road"),
    ])
    q = [("partial-ends", _lerp(one, 0.25), _lerp(three, 0.6)), ("partial-ends-rev", _lerp(three, 0.6), _lerp(one, 0.25)),
         ("single-fwd", _lerp(one, 0.25), _lerp(one, 0.75)), ("single-back", _lerp(one, 0.75), _lerp(one, 0.25)),
         ("mid-to-mid", _lerp(two, 0.3), _lerp(two, 0.8))]
    return g, q


def build_oneway(tmp):
    P = {"A": (0, 0), "B": (S, 0), "C": (2 * S, 0)}
    g = _graph(tmp, [
        seg("AB", [P["A"], P["B"]], [("A", 0), ("B", 1)]),
        seg("BC", [P["B"], P["C"]], [("B", 0), ("C", 1)], access=ONE_WAY),  # one-way into a dead end
    ])
    o, d = (0.0, 1.8 * S), (0.0, 1.2 * S)
    return g, [("unreachable", o, d), ("legal", d, o), ("upstream", (0.0, 0.2 * S), (0.0, 1.8 * S))]


def build_grid8x6(tmp, seed=7, nx=8, ny=6):
    """8x6 jittered grid, mixed classes, ~12% one-way, ~6% gated: enough structure for real tiles."""
    rng = random.Random(seed)
    P = {(i, j): ((i + rng.uniform(-0.15, 0.15)) * S, (j + rng.uniform(-0.15, 0.15)) * S)
         for i in range(nx) for j in range(ny)}
    gate = [{"access_type": "allowed", "when": {"using": ["at_destination"]}, "between": None}]
    rows = []

    def add(id_, a, b):
        kw = {}
        r = rng.random()
        if r < 0.12:
            kw["access"] = ONE_WAY
        elif r < 0.18:
            kw["access"] = gate
        primary = (a[1] in (1, 4) and b[1] == a[1])
        if primary:
            kw.update(cls="primary", name="Main Street", routes=[{"network": "US:US", "ref": "41"}],
                      speed=[{"max_speed": {"value": 45, "unit": "mph"}}])
        rows.append(seg(id_, [P[a], P[b]], [(f"n{a[0]}_{a[1]}", 0), (f"n{b[0]}_{b[1]}", 1)], **kw))

    for j in range(ny):
        for i in range(nx - 1):
            add(f"H{i}_{j}", (i, j), (i + 1, j))
    for i in range(nx):
        for j in range(ny - 1):
            add(f"V{i}_{j}", (i, j), (i, j + 1))
    g = _graph(tmp, rows)
    qr = random.Random(seed + 1)
    pts = lambda: (qr.uniform(-0.2, ny - 0.8) * S, qr.uniform(-0.2, nx - 0.8) * S)
    q = [(f"r{i:02d}", pts(), pts()) for i in range(44)]
    # a few deliberately near/far pairs
    q += [("corner-to-corner", (0.0, 0.0), ((ny - 1) * S, (nx - 1) * S)),
          ("corner-to-corner-rev", ((ny - 1) * S, (nx - 1) * S), (0.0, 0.0)),
          ("neighbours", (2.5 * S, 3.2 * S), (2.5 * S, 3.7 * S))]
    return g, q


BUILDERS = {
    "grid3x2": build_grid3x2,
    "loop": build_loop,
    "chain": build_chain,
    "oneway": build_oneway,
    "grid8x6": build_grid8x6,
}


# ---- export

def _scenario_key(name, profile, params, when_key):
    time_key = "free" if when_key is None else \
        f"wd{WHEN[when_key].weekday()}-m{WHEN[when_key].hour * 60 + WHEN[when_key].minute}"
    params_key = _h16(json.dumps(dataclasses.asdict(params), sort_keys=True))
    return profile, _h16(profile), time_key, params_key


def export_fixture(name: str) -> str:
    saved = CostModel.traffic_factor
    CostModel.traffic_factor = _synthetic_factor
    try:
        with tempfile.TemporaryDirectory() as tmp:
            g, queries = BUILDERS[name](Path(tmp))
            return _render(name, g, queries)
    finally:
        CostModel.traffic_factor = saved


def _render(name, g, queries) -> str:
    out = ["fixture 1", f"name {name}", f"data_version {name}-s1", f"nodes {g.n_nodes}"]
    out += [f"node {_f(g.node_lat[i])} {_f(g.node_lon[i])}" for i in range(g.n_nodes)]
    out.append(f"edges {g.n_edges}")
    out += [f"edge {int(g.src[e])} {int(g.dst[e])} {_f(g.length_m[e])}" for e in range(g.n_edges)]

    routers = []
    for sname, profile, params, when_key in SCENARIOS:
        model = CostModel(g, params)
        routers.append((sname, profile, params, when_key, model, Router(g, model)))
    base = routers[0][5]
    t_in, t_out = base.t_in, base.t_out
    for r in routers[1:]:
        assert np.array_equal(r[5].t_in, t_in) and np.array_equal(r[5].t_out, t_out), "arc set must not depend on params"
    out.append(f"arcs {len(t_in)}")
    out += [f"arc {int(a)} {int(b)}" for a, b in zip(t_in, t_out)]

    # snaps do not depend on the cost model
    snapped = []
    for label, o, d in queries:
        try:
            snapped.append((label, o, d, base.snap(*o), base.snap(*d)))
        except ValueError as e:
            print(f"  [{name}] skipping {label}: {e}", file=sys.stderr)

    for sname, profile, params, when_key, model, router in routers:
        when = WHEN.get(when_key)
        traffic = when_key is not None
        key = _scenario_key(sname, profile, params, when_key)
        router._weights(when, traffic)
        edge_time = np.array(router.edge_time)
        arc_cost = np.array(router.arc_w)
        arc_real = np.asarray(model.turn_costs(t_in, t_out, routing=False), dtype=float)
        out += [f"scenario {sname}", "key " + " ".join(key),
                "edge_time " + " ".join(_f(x) for x in edge_time),
                "arc_cost " + " ".join(_f(x) for x in arc_cost),
                "arc_real " + " ".join(_f(x) for x in arc_real)]
        for label, o, d, src, dst in snapped:
            head = f"query {label} src {_frac_list(src.edges)} dst {_frac_list(dst.edges)}"
            try:
                (path,) = router.search(src, dst, when, traffic=traffic, alternatives=0)
            except ValueError as e:
                assert "no route found" in str(e), e
                out.append(f"{head} err no_route")
                continue
            times, turns = router.path_times(path)
            lengths = g.length_m[path.edges] * traversed_fractions(len(path.edges), path.start_frac, path.end_frac)
            dist, dur = float(lengths.sum()), float((times + turns).sum())
            if traffic:  # the exporter itself must agree with the public #55 entry point
                eng = SimpleNamespace(graph=g, model=model, router=router)
                got = route_summary(eng, o, d, when)
                assert math.isclose(got[0], dist, rel_tol=1e-12, abs_tol=1e-9) and \
                    math.isclose(got[1], dur, rel_tol=1e-12, abs_tol=1e-9), (label, got, (dist, dur))
            out.append(f"{head} ok {_f(path.cost)} {_f(dist)} {_f(dur)} {','.join(str(int(e)) for e in path.edges)}")
        out.append("end")
    return "\n".join(out) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--check", action="store_true", help="do not write; fail if committed fixtures differ")
    ap.add_argument("names", nargs="*", default=list(BUILDERS))
    args = ap.parse_args()
    FIXTURES.mkdir(exist_ok=True)
    bad = 0
    for name in args.names:
        text = export_fixture(name)
        path = FIXTURES / f"{name}.txt"
        if args.check:
            same = path.exists() and path.read_text(encoding="utf-8") == text
            print(f"{'ok  ' if same else 'DIFF'} {path.name}")
            bad += not same
        else:
            path.write_text(text, encoding="utf-8", newline="\n")
            print(f"wrote {path.relative_to(ROOT)} ({len(text):,} bytes)")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
