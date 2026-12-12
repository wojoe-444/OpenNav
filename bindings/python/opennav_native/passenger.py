"""Opt-in Rust passenger routing for a real `opennav.engine` RoadGraph (#81).

    from opennav.engine import Engine
    from opennav_native.passenger import native_engine

    eng = Engine.load("atlanta")                 # the normal Python engine (local data only)
    fast = native_engine(eng)                    # same graph + cost model, Rust snap and search
    OpenNavProvider().route_points(fast, request, o, d)   # full RouteResult: steps, alternates...
    route_summary(fast, o, d, departure)                  # distance and ETA only

`native_engine(eng)` returns an object with the `graph`, `model` and `router` attributes that
`OpenNavProvider.route_points` and `route_summary` read, so the unchanged Python guidance,
congestion, warnings and summary code runs on paths found in Rust. Nothing in `opennav` imports
this module: the default engine, CLI and viewer behave exactly as before.

What runs where (`CAPABILITIES` holds the same table for programmatic checks):

* Rust: snapping (`Router.snap`), the exact turn-aware best path with partial first and last
  edges, via-node alternatives (`Router.search`) and per-traversal times (`Router.path_times`).
* Python, reused unchanged: traffic and turn weights (`CostModel.edge_times`, `turn_costs`), the
  free-flow times, route geometry slicing and all guidance text.
* Not supported: `search(..., override=...)` (map matching / calibration) raises
  `NotImplementedError`. Use the Python router for those.
"""
from __future__ import annotations

import dataclasses
from collections import OrderedDict
from datetime import datetime

from ._native import Graph, NoRouteError, PassengerGraph, PassengerRouter

CAPABILITIES = {
    "snap": "rust",
    "best_path": "rust",
    "turn_restrictions": "rust",
    "alternatives": "rust",
    "path_times": "rust",
    "traffic_weights": "python",   # CostModel evaluates weights; Rust routes on them
    "guidance": "python",          # opennav.engine.guidance, unchanged
    "geometry": "python",
    "override_weights": None,      # map matching / calibration: not supported
}


def supports(feature: str) -> bool:
    """True if `feature` (a `CAPABILITIES` key) is available through the native engine."""
    return CAPABILITIES.get(feature) is not None


def _search_types():
    from opennav.engine.search import Path, Snap
    return Path, Snap


def _native_path_type():
    Path, _ = _search_types()

    @dataclasses.dataclass
    class NativePath(Path):
        """`opennav.engine.search.Path` plus what Rust computed for it."""
        times: list = dataclasses.field(default_factory=list)
        turns: list = dataclasses.field(default_factory=list)
        method: str = ""

    return NativePath


class NativeRouter:
    """Drop-in for the parts of `opennav.engine.search.Router` the provider and summary use."""

    MAX_WEIGHT_SETS = 4  # routers kept per departure-time key (least recently used dropped)

    def __init__(self, g, model, py_router, *, tiles=None):
        import numpy as np

        from opennav.engine.graph import F_LINK, TRUNK
        self.g, self.model = g, model
        self._k = py_router._k                       # the oracle's snap metric
        self.t_in, self.t_out = py_router.t_in, py_router.t_out
        self.turn_route = py_router.turn_route       # model-dependent turn routing costs
        self.turn_real = model.turn_costs(self.t_in, self.t_out, routing=False)
        self.tiles = None if tiles is None else [int(x) for x in tiles]
        self.graph = Graph(g.node_lat.tolist(), g.node_lon.tolist(), g.src.tolist(), g.dst.tolist(),
                           g.length_m.tolist(), self.t_in.tolist(), self.t_out.tolist(),
                           data_version=str(g.meta.get("release", "")) if isinstance(g.meta, dict) else "")
        highway = (g.cls <= TRUNK) | ((g.flags & F_LINK) != 0)
        geom = np.asarray(g.geom, dtype=float)
        self.pgraph = PassengerGraph(self.graph, g.geom_off.tolist(), geom[:, 0].tolist(), geom[:, 1].tolist(),
                                     highway.tolist(), g.seg_idx.tolist(), g.piece_idx.tolist(),
                                     float(self._k[0]), float(self._k[1]))
        self._routers: OrderedDict = OrderedDict()
        self._cache_key = None
        self.edge_time = None
        self._NativePath = _native_path_type()
        self._Path, self._Snap = _search_types()

    # ---- weights: evaluated by the Python cost model, cached per time key like Router._weights
    def _router(self, when: datetime | None, traffic: bool) -> PassengerRouter:
        if traffic:
            when = when or datetime.now()
            key = (when.weekday(), when.hour * 60 + when.minute, True)
        else:
            key = (None, None, False)
        r = self._routers.get(key)
        if r is None:
            edge_time = self.model.edge_times(when, traffic=traffic)
            arc_cost = self.turn_route + edge_time[self.t_out]
            r = (PassengerRouter(self.pgraph, edge_time.tolist(), arc_cost.tolist(), self.turn_real.tolist(),
                                 tiles=self.tiles, time_key=repr(key)), edge_time)
            self._routers[key] = r
            while len(self._routers) > self.MAX_WEIGHT_SETS:
                self._routers.popitem(last=False)
        self._routers.move_to_end(key)
        self._cache_key = key
        self.edge_time = r[1]
        return r[0]

    # ---- the Router interface
    def snap(self, lat: float, lon: float, allow_highway: bool = False, k: int = 64):
        got = self.pgraph.snap(float(lat), float(lon), allow_highway, int(k))
        if got is None:
            raise ValueError(f"no drivable road near {lat},{lon}")
        plat, plon, dist, edges = got
        return self._Snap(lat=plat, lon=plon, dist_m=dist, edges=[(int(e), float(f)) for e, f in edges])

    def search(self, src, dst, when: datetime | None, traffic: bool = True, alternatives: int = 2,
               max_stretch: float = 0.3, max_share: float = 0.7, override=None):
        if override is not None:
            raise NotImplementedError("the native passenger router does not take override weights; "
                                      "use opennav.engine.search.Router for map matching")
        r = self._router(when, traffic)
        try:
            found = r.search([(int(e), float(f)) for e, f in src.edges],
                             [(int(e), float(f)) for e, f in dst.edges],
                             int(alternatives), float(max_stretch), float(max_share))
        except NoRouteError:
            raise ValueError("no route found between origin and destination") from None
        return [self._NativePath(edges=[int(e) for e in p.edges], cost=p.cost, start_frac=p.start_frac,
                                 end_frac=p.end_frac, times=list(p.times), turns=list(p.turns), method=p.method)
                for p in found]

    def path_times(self, p):
        import numpy as np
        if isinstance(p, self._NativePath) and len(p.times) == len(p.edges):
            return np.asarray(p.times, dtype=float), np.asarray(p.turns, dtype=float)
        from opennav.engine.search import Router
        return Router.path_times(self, p)

    def path_free_times(self, p):
        from opennav.engine.search import Router
        return Router.path_free_times(self, p)

    def path_parts(self, p, src, dst):
        from opennav.engine.search import Router
        return Router.path_parts(self, p, src, dst)

    def path_geometry(self, p, src, dst):
        from opennav.engine.search import Router
        return Router.path_geometry(self, p, src, dst)


class NativeEngine:
    """`graph`, `model` and a `NativeRouter`: what `route_points` and `route_summary` need."""

    def __init__(self, engine, *, tiles=None):
        self.graph = engine.graph
        self.model = engine.model
        self.router = NativeRouter(engine.graph, engine.model, engine.router, tiles=tiles)
        self.capabilities = dict(CAPABILITIES)


def native_engine(engine, *, tiles=None) -> NativeEngine:
    """Wrap an `opennav.engine.Engine` (or anything with `graph`, `model`, `router`) for Rust routing.

    `tiles`: optional tile id per edge; the best path (no alternatives) then uses the shortcut
    overlay with an exact fallback. Answers are identical either way.
    """
    return NativeEngine(engine, tiles=tiles)
