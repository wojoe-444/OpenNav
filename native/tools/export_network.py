"""Export a local OpenNav road graph as a network file for the native router and CLI (#74).

The output is the `fixture 1` text format read by `opennav_shortcuts::api::Network` and by
`opennav-shortcuts route|batch|bench|check` (see `native/api.md`): the engine's own turn-aware line
graph (`Router.t_in/t_out`) plus one weight scenario per requested departure, computed by the
production `CostModel`/`Router` exactly as `export_fixtures.py` does. Nothing is downloaded and
nothing under `opennav/` is modified.

Inputs (pick one; all local):
    --graph PATH        a graph pickle written by `RoadGraph.save` (a built region's graph.pkl).
                        Pickle runs code on load: only pass files you built yourself.
    --segments PATH     an Overture-shaped segments.parquet, built with the engine's `build_graph`
    --fernbrook         the generated Fernbrook demo town (examples/fernbrook.py), no files needed

Scenarios: `--free` (free flow) and/or `--depart ISO-TIME` (repeatable; traffic model at that local
weekday and minute). Default: free flow only.

`--sample N` adds N random point-to-point queries per scenario, snapped by the Python engine and
answered by its `Router.search` (routing cost, `route_summary`-equivalent distance and ETA, edge
path). Those lines make the file a regression oracle: `opennav-shortcuts check FILE` then replays
them against the Rust searches, with and without shortcuts.

    python native/tools/export_network.py --fernbrook --free --depart 2026-12-16T08:00 --sample 200 -o fernbrook.txt
"""
from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import math
import random
import sys
from datetime import datetime
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "examples")]

import numpy as np  # noqa: E402

from opennav.engine.graph import RoadGraph, build_graph  # noqa: E402
from opennav.engine.profile import CostModel, Params  # noqa: E402
from opennav.engine.search import Router, traversed_fractions  # noqa: E402


def _h16(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _f(x) -> str:
    x = float(x)
    if not math.isfinite(x):
        raise ValueError("network files hold finite numbers only")
    return repr(x)


def _token(s: str) -> str:
    s = "-".join(str(s).split())
    if not s:
        raise ValueError("empty name")
    return s


def _data_version(g: RoadGraph) -> str:
    h = hashlib.sha256()
    for a in (g.src, g.dst, g.length_m, g.node_lat, g.node_lon):
        h.update(np.ascontiguousarray(a).tobytes())
    return h.hexdigest()[:16]


def render(name: str, g: RoadGraph, departures: list[datetime | None], params: Params,
           sample: int = 0, seed: int = 1, profile: str = "car@1") -> str:
    model = CostModel(g, params)
    router = Router(g, model)
    t_in, t_out = router.t_in, router.t_out
    out = ["fixture 1", f"name {_token(name)}", f"data_version {_data_version(g)}", f"nodes {g.n_nodes}"]
    out += [f"node {_f(g.node_lat[i])} {_f(g.node_lon[i])}" for i in range(g.n_nodes)]
    out.append(f"edges {g.n_edges}")
    out += [f"edge {int(g.src[e])} {int(g.dst[e])} {_f(g.length_m[e])}" for e in range(g.n_edges)]
    out.append(f"arcs {len(t_in)}")
    out += [f"arc {int(a)} {int(b)}" for a, b in zip(t_in, t_out)]

    snapped = []
    if sample:
        rng = random.Random(seed)
        lat0, lat1 = float(g.node_lat.min()), float(g.node_lat.max())
        lon0, lon1 = float(g.node_lon.min()), float(g.node_lon.max())
        while len(snapped) < sample:
            o = (rng.uniform(lat0, lat1), rng.uniform(lon0, lon1))
            d = (rng.uniform(lat0, lat1), rng.uniform(lon0, lon1))
            try:
                snapped.append((f"q{len(snapped):04d}", router.snap(*o), router.snap(*d)))
            except ValueError:
                continue

    params_key = _h16(json.dumps(dataclasses.asdict(params), sort_keys=True))
    arc_real = np.asarray(model.turn_costs(t_in, t_out, routing=False), dtype=float)
    for when in departures:
        traffic = when is not None
        sname = "free" if when is None else when.strftime("%a-%H%M").lower()
        time_key = "free" if when is None else f"wd{when.weekday()}-m{when.hour * 60 + when.minute}"
        router._weights(when, traffic)
        out += [f"scenario {sname}", f"key {profile} {_h16(profile)} {time_key} {params_key}",
                "edge_time " + " ".join(_f(x) for x in np.asarray(router.edge_time)),
                "arc_cost " + " ".join(_f(x) for x in np.asarray(router.arc_w)),
                "arc_real " + " ".join(_f(x) for x in arc_real)]
        for label, src, dst in snapped:
            fr = lambda s: ",".join(f"{int(e)}:{_f(f)}" for e, f in s.edges)  # noqa: E731
            head = f"query {label} src {fr(src)} dst {fr(dst)}"
            try:
                (path,) = router.search(src, dst, when, traffic=traffic, alternatives=0)
            except ValueError as e:
                if "no route found" not in str(e):
                    raise
                out.append(f"{head} err no_route")
                continue
            times, turns = router.path_times(path)
            lengths = g.length_m[path.edges] * traversed_fractions(len(path.edges), path.start_frac, path.end_frac)
            out.append(f"{head} ok {_f(path.cost)} {_f(lengths.sum())} {_f((times + turns).sum())} "
                       + ",".join(str(int(e)) for e in path.edges))
        out.append("end")
    return "\n".join(out) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--graph", type=Path)
    src.add_argument("--segments", type=Path)
    src.add_argument("--fernbrook", action="store_true")
    ap.add_argument("--free", action="store_true", help="add a free-flow scenario")
    ap.add_argument("--depart", action="append", default=[], help="add a traffic scenario (ISO local time)")
    ap.add_argument("--sample", type=int, default=0, help="random oracle queries per scenario")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--name")
    ap.add_argument("-o", "--out", type=Path, required=True)
    a = ap.parse_args()

    if a.fernbrook:
        import fernbrook
        g, name = fernbrook.build_graph_in_memory(), "fernbrook"
    elif a.segments:
        g, name = build_graph(a.segments, log=lambda *_: None), a.segments.stem
    else:
        g, name = RoadGraph.load(a.graph), a.graph.parent.name or a.graph.stem
    departures: list[datetime | None] = ([None] if a.free or not a.depart else [])
    departures += [datetime.fromisoformat(d) for d in a.depart]
    text = render(a.name or name, g, departures, Params.load(), a.sample, a.seed)
    a.out.write_text(text, encoding="utf-8", newline="\n")
    print(f"wrote {a.out} ({len(text):,} bytes): {g.n_nodes} nodes, {g.n_edges} edges, "
          f"{len(departures)} scenario(s), {a.sample} queries each")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
