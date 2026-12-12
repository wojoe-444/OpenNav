"""Offline timing for the #81 passenger path: Python `Router` vs `opennav_native.passenger`.

Builds a synthetic jittered city grid with `opennav.engine.graph.build_graph` in a temporary
directory (no downloads), then times snapping, `search` with and without alternatives, and the
full `OpenNavProvider.route_points` (guidance included) on both engines, checking every answer.

    python bindings/bench_passenger.py --nx 40 --ny 40 --pairs 100
"""
from __future__ import annotations

import argparse
import importlib.util
import math
import random
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from opennav.engine.profile import CostModel, Params  # noqa: E402
from opennav.engine.search import Router  # noqa: E402
from opennav.models import RouteRequest  # noqa: E402
from opennav.providers.opennav_local import OpenNavProvider  # noqa: E402
from opennav_native.passenger import native_engine  # noqa: E402

WHEN = datetime(2026, 11, 18, 8, 15, tzinfo=timezone(timedelta(hours=-5)))


def _exporter():
    path = ROOT / "native" / "tools" / "export_fixtures.py"
    spec = importlib.util.spec_from_file_location("_bench_export", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--nx", type=int, default=40)
    ap.add_argument("--ny", type=int, default=40)
    ap.add_argument("--pairs", type=int, default=100)
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args()

    with tempfile.TemporaryDirectory() as tmp:
        t0 = time.perf_counter()
        g, _ = _exporter().build_grid8x6(Path(tmp), seed=a.seed, nx=a.nx, ny=a.ny)
        model = CostModel(g, Params())
        py = SimpleNamespace(graph=g, model=model, router=Router(g, model))
        t1 = time.perf_counter()
        rs = native_engine(py)
        t2 = time.perf_counter()
    print(f"graph: {g.n_edges} edges, {len(py.router.t_in)} turns; Python Router {t1 - t0:.2f} s "
          f"(incl. build), native_engine {t2 - t1:.2f} s")

    rng = random.Random(a.seed)
    lat0, lat1, lon0, lon1 = g.node_lat.min(), g.node_lat.max(), g.node_lon.min(), g.node_lon.max()
    pts = [((rng.uniform(lat0, lat1), rng.uniform(lon0, lon1)), (rng.uniform(lat0, lat1), rng.uniform(lon0, lon1)))
           for _ in range(a.pairs)]
    rs.router.search(*(rs.router.snap(*p) for p in pts[0]), WHEN, alternatives=0)  # build weights once
    py.router.search(*(py.router.snap(*p) for p in pts[0]), WHEN, alternatives=0)

    def timed(label, fn):
        out = {}
        for name, eng in (("python", py), ("native", rs)):
            t = time.perf_counter()
            out[name] = [fn(eng, o, d) for o, d in pts]
            out[name + "_s"] = time.perf_counter() - t
        n = len(pts)
        print(f"{label:<28} python {n / out['python_s']:8.1f}/s   native {n / out['native_s']:8.1f}/s   "
              f"x{out['python_s'] / out['native_s']:.1f}")
        return out

    snaps = timed("snap (2 points)", lambda e, o, d: (e.router.snap(*o), e.router.snap(*d)))
    sn = dict(python=snaps["python"], native=snaps["native"])

    def search(alts):
        def f(e, o, d):
            s, t = sn["python" if e is py else "native"][pts.index((o, d))]
            return e.router.search(s, t, WHEN, alternatives=alts)
        return f

    best = timed("search, best path only", search(0))
    alts = timed("search, 2 alternatives", search(2))
    bad = sum(not math.isclose(x[0].cost, y[0].cost, rel_tol=1e-9) for x, y in zip(best["python"], best["native"]))
    same_alts = sum([p.edges for p in x] == [p.edges for p in y] for x, y in zip(alts["python"], alts["native"]))
    provider = OpenNavProvider(traffic_model=True, alternatives=2)
    req = RouteRequest("o", "d", departure=WHEN, alternatives=True)
    full = timed("route_points (guidance)", lambda e, o, d: provider.route_points(e, req, o, d))
    same_full = sum([r.steps for r in x.routes] == [r.steps for r in y.routes]
                    for x, y in zip(full["python"], full["native"]))
    print(f"parity: best cost mismatches {bad}/{len(pts)}, identical alternative sets {same_alts}/{len(pts)}, "
          f"identical steps {same_full}/{len(pts)}")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
