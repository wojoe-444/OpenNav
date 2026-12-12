"""Check the oracle fixtures without Rust and without the OpenNav engine.

A from-scratch Python re-implementation of the augmented-graph search (start copies, partial first
and last edges, weight clamp) reads `native/fixtures/*.txt` and confirms that every recorded
answer is self-consistent:
  * the recorded cost is the optimum of the recorded weights (not just *a* path's cost),
  * the recorded path is legal and re-costs to the recorded cost,
  * recorded distance and ETA equal what the path gives under the oracle's formulas,
  * "err no_route" queries really have no route.
This is the gate to use on a machine without a Rust toolchain: if it passes, the fixtures are a
faithful target for the Rust code, and any later Rust failure is in the Rust code, not the data.

Standard library only. Usage:  python native/tools/verify_fixtures.py [FIXTURE.txt ...]
"""
from __future__ import annotations

import heapq
import math
import sys
from pathlib import Path

sys.dont_write_bytecode = True
FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"
MIN_ARC = 1e-6
TOL = 1e-9


def clamp(w: float) -> float:
    return max(w, MIN_ARC) if math.isfinite(w) else w


def close(a: float, b: float) -> bool:
    return abs(a - b) <= TOL * max(abs(a), abs(b), 1.0)


def parse(path: Path):
    lines = [ln.split() for ln in path.read_text(encoding="utf-8").splitlines()]
    it = iter(lines)

    def take(kw):
        t = next(it)
        assert t[0] == kw, f"expected {kw}, got {t[:3]}"
        return t[1:]

    assert take("fixture") == ["1"]
    name = " ".join(take("name"))
    take("data_version")
    nn = int(take("nodes")[0])
    for _ in range(nn):
        take("node")
    ne = int(take("edges")[0])
    edges = [take("edge") for _ in range(ne)]
    tail = [int(e[0]) for e in edges]
    head = [int(e[1]) for e in edges]
    length = [float(e[2]) for e in edges]
    na = int(take("arcs")[0])
    arcs = [tuple(int(x) for x in take("arc")) for _ in range(na)]
    scenarios = []
    for t in it:
        assert t[0] == "scenario", t[:2]
        sname = " ".join(t[1:])
        key = take("key")
        et = [float(x) for x in take("edge_time")]
        ac = [float(x) for x in take("arc_cost")]
        ar = [float(x) for x in take("arc_real")]
        assert len(et) == ne and len(ac) == na and len(ar) == na
        queries = []
        while True:
            q = next(it)
            if q[0] == "end":
                break
            assert q[0] == "query" and q[2] == "src" and q[4] == "dst", q[:6]
            snap = lambda s: [(int(a), float(b)) for a, b in (p.split(":") for p in s.split(","))]
            rec = {"label": q[1], "src": snap(q[3]), "dst": snap(q[5])}
            if q[6] == "err":
                assert q[7] == "no_route"
                rec["expect"] = None
            else:
                rec["expect"] = (float(q[7]), float(q[8]), float(q[9]), [int(x) for x in q[10].split(",")])
            queries.append(rec)
        scenarios.append((sname, key, et, ac, ar, queries))
    return name, tail, head, length, arcs, scenarios


def search(n, out_arcs, et, ac, src, dst):
    """Cheapest cost S -> T in the augmented graph, as in Router.search; None if unreachable."""
    frac_s, frac_t = dict(src), dict(dst)
    offset = max(et[e] for e in frac_t) + 1.0
    S, T, C0 = n, n + 1, n + 2
    dist = {S: 0.0}
    heap = [(0.0, S)]
    done = set()
    while heap:
        d, u = heapq.heappop(heap)
        if u in done:
            continue
        done.add(u)
        if u == T:
            return d - offset
        succ = []
        if u == S:
            succ = [(C0 + i, clamp((1 - f) * et[e])) for i, (e, f) in enumerate(src)]
        elif u >= C0:
            e, fs = src[u - C0]
            succ = [(o, ac[a]) for a, o in out_arcs[e]]
            if e in frac_t and frac_t[e] >= fs:
                succ.append((T, clamp(offset - (1 - frac_t[e]) * et[e])))
        else:
            succ = [(o, ac[a]) for a, o in out_arcs[u]]
            if u in frac_t:
                succ.append((T, clamp(offset - (1 - frac_t[u]) * et[u])))
        for v, w in succ:
            if math.isfinite(w) and d + w < dist.get(v, math.inf):
                dist[v] = d + w
                heapq.heappush(heap, (d + w, v))
    return None


def path_cost(arc_ix, ac, et, src, dst, path):
    frac_s, frac_t = dict(src), dict(dst)
    if path[0] not in frac_s or path[-1] not in frac_t:
        return None
    offset = max(et[e] for e in frac_t) + 1.0
    c = clamp((1 - frac_s[path[0]]) * et[path[0]])
    if len(path) == 1:
        if frac_t[path[0]] < frac_s[path[0]]:
            return None
    else:
        for a, b in zip(path, path[1:]):
            if (a, b) not in arc_ix:
                return None
            c += ac[arc_ix[(a, b)]]
    c += clamp(offset - (1 - frac_t[path[-1]]) * et[path[-1]])
    return c - offset


def check(path: Path) -> tuple[int, int, list[str]]:
    name, tail, head, length, arcs, scenarios = parse(path)
    n = len(tail)
    bad = []
    for i, (a, b) in enumerate(arcs):
        if head[a] != tail[b]:
            bad.append(f"arc {i}: {a}->{b} does not meet at a node")
        if i and arcs[i - 1][0] > a:
            bad.append(f"arc {i}: not sorted by incoming edge")
    out_arcs = [[] for _ in range(n)]
    arc_ix = {}
    for i, (a, b) in enumerate(arcs):
        out_arcs[a].append((i, b))
        arc_ix[(a, b)] = i
    checked = routed = 0
    for sname, key, et, ac, ar, queries in scenarios:
        for q in queries:
            checked += 1
            ctx = f"{path.name}/{sname}/{q['label']}"
            best = search(n, out_arcs, et, ac, q["src"], q["dst"])
            if q["expect"] is None:
                if best is not None:
                    bad.append(f"{ctx}: recorded no route but cost {best} exists")
                continue
            routed += 1
            cost, dist, dur, edges = q["expect"]
            if best is None or not close(best, cost):
                bad.append(f"{ctx}: recorded cost {cost} is not the optimum {best}")
            pc = path_cost(arc_ix, ac, et, q["src"], q["dst"], edges)
            if pc is None or not close(pc, cost):
                bad.append(f"{ctx}: recorded path re-costs to {pc}, recorded {cost}")
            fs, ft = dict(q["src"])[edges[0]], dict(q["dst"])[edges[-1]]
            frac = [ft - fs] if len(edges) == 1 else [1 - fs] + [1.0] * (len(edges) - 2) + [ft]
            d = sum(length[e] * f for e, f in zip(edges, frac))
            t = sum(et[e] * f for e, f in zip(edges, frac)) + sum(ar[arc_ix[(a, b)]] for a, b in zip(edges, edges[1:]))
            if not (close(d, dist) and close(t, dur)):
                bad.append(f"{ctx}: recorded (distance, ETA) {(dist, dur)} != recomputed {(d, t)}")
    return checked, routed, bad


def main(argv) -> int:
    files = [Path(a) for a in argv] or sorted(FIXTURES.glob("*.txt"))
    if not files:
        print("no fixtures; run python native/tools/export_fixtures.py", file=sys.stderr)
        return 2
    failed = False
    for f in files:
        checked, routed, bad = check(f)
        print(f"{'ok  ' if not bad else 'FAIL'} {f.name}: {checked} queries ({routed} routed, {checked - routed} no-route)")
        for b in bad[:20]:
            print("     ", b)
        failed |= bool(bad)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
