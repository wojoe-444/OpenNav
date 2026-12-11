"""OpenNav's own router as a provider: OpenStreetMap roads (via Overture Maps),
turn-aware routing, a time-of-day traffic model, Google-style guidance.

Origin/destination: "lat,lon", or an address resolved by `opennav.geocode`
(Overture address points). Road data is downloaded and built once per region
into the local data dir (see `opennav data build`).
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import numpy as np

from .. import polyline, traffic
from ..models import CongestedSegment, Route, RouteRequest, RouteResult, Step
from .base import ProviderError, RoutingProvider


def parse_latlon(text: str) -> tuple[float, float] | None:
    try:
        lat, lon = (float(p) for p in text.split(","))
        return lat, lon
    except ValueError:
        return None


class OpenNavProvider(RoutingProvider):
    name = "opennav"
    stores_responses = False  # our own answers are recomputed, never stored as ground truth

    def __init__(self, region: str | None = None, alternatives: int = 2, traffic_model: bool = True,
                 params=None, geocoder=None):
        self.region = region
        self.n_alternatives = alternatives
        self.traffic_model = traffic_model
        self.params = params
        self._geocoder = geocoder

    # ---- geocoding
    def resolve(self, text: str) -> tuple[float, float]:
        ll = parse_latlon(text)
        if ll:
            return ll
        if self._geocoder is None:
            from ..geocode import OvertureGeocoder
            self._geocoder = OvertureGeocoder()
        hit = self._geocoder.geocode(text)
        if hit is None:
            raise ProviderError(f"could not geocode {text!r}; pass 'lat,lon' instead")
        return hit

    def engine(self, points):
        from ..data.regions import region_for
        from ..engine import Engine
        eng = Engine.load(self.region or region_for(points))
        if self.params is not None and eng.model.p is not self.params:
            eng.model.p = self.params
            eng.model.recompute()
            eng.router.turn_route = eng.model.turn_costs(eng.router.t_in, eng.router.t_out, routing=True)
            eng.router._cache_key = None
        return eng

    # ---- RoutingProvider
    def fetch_raw(self, request: RouteRequest) -> dict[str, Any]:
        result = self.route(request)
        return {"provider": self.name, "fetched_at": datetime.now(timezone.utc).isoformat(),
                "result": result.to_dict()}

    def parse(self, request: RouteRequest, raw: dict[str, Any]) -> RouteResult:
        return RouteResult.from_dict(raw["result"], request=request)

    def route(self, request: RouteRequest) -> RouteResult:
        o = self.resolve(request.origin)
        d = self.resolve(request.destination)
        eng = self.engine([o, d])
        return self.route_points(eng, request, o, d)

    def route_points(self, eng, request: RouteRequest, o, d) -> RouteResult:
        from ..engine.guidance import Guidance, destination_side, warnings_for
        from ..engine.search import traversed_fractions
        g, router = eng.graph, eng.router
        try:
            s = router.snap(*o)
            t = router.snap(*d)
        except ValueError as e:
            raise ProviderError(str(e)) from None
        n_alt = self.n_alternatives if request.alternatives else 0
        try:
            paths = router.search(s, t, request.departure, traffic=self.traffic_model, alternatives=n_alt)
        except ValueError as e:
            raise ProviderError(str(e)) from None
        guide = Guidance(g)
        factor = eng.model.traffic_factor(request.departure) if self.traffic_model else None
        routes, run_lists = [], []
        for p in paths:
            times, turns = router.path_times(p)
            free = router.path_free_times(p)
            lengths = g.length_m[p.edges] * traversed_fractions(len(p.edges), p.start_frac, p.end_frac)
            edge_t = times + turns
            edge_static = free + turns
            side = destination_side(g, p.edges[-1], d[0], d[1], t.lat, t.lon)
            steps = guide.steps(p.edges, edge_t, edge_static, lengths, dest_side=side)
            runs = guide.last_runs
            total = float(lengths.sum())
            summary, shares = guide.summary(runs, total)
            geom = [(s.lat, s.lon)]
            for e in p.edges:
                geom += [(float(a), float(b)) for a, b in g.edge_geom(e)]
            geom.append((t.lat, t.lon))
            r = Route(
                duration_s=float(edge_t.sum()), static_duration_s=float(edge_static.sum()),
                distance_m=total, summary=summary, warnings=warnings_for(g, p.edges),
                steps=steps, geometry=geom,
            )
            if factor is not None:
                r.congestion = _congestion(p.edges, lengths, factor, runs)
            routes.append(r)
            run_lists.append(shares)
        order = sorted(range(len(routes)), key=lambda i: routes[i].duration_s)
        routes = [routes[i] for i in order]
        run_lists = [run_lists[i] for i in order]
        _disambiguate(routes, run_lists)
        for i, r in enumerate(routes):
            r.labels = ["DEFAULT_ROUTE"] if i == 0 else ["DEFAULT_ROUTE_ALTERNATE"]
        result = RouteResult(
            request=request, provider=self.name, routes=routes,
            origin_resolved=f"{o[0]:.6f},{o[1]:.6f}", destination_resolved=f"{d[0]:.6f},{d[1]:.6f}",
            fetched_at=datetime.now(timezone.utc),
        )
        return traffic.annotate(result)


def _congestion(edges, lengths, factor, runs) -> list[CongestedSegment]:
    """Contiguous slow/jam stretches along the route, in traveled meters.

    ``lengths[i]`` is the clipped length actually driven on ``edges[i]`` (partial first/last
    edges, repeated edges counted per traversal). Roads come from the step runs by position,
    since the same edge can appear twice with different roads. A normal-speed edge ends the
    current stretch; stretches merge only when road and severity agree, then the 400 m
    minimum applies to the merged total."""
    road_at: list[str | None] = []
    for r in runs:
        road_at += [r.label or None] * len(r.edges)
    if len(road_at) != len(edges):  # runs always partition the route; stay safe if that ever changes
        road_at = [None] * len(edges)
    out: list[CongestedSegment] = []
    cur: CongestedSegment | None = None
    for i, e in enumerate(edges):
        m = float(lengths[i])
        if m <= 0:
            continue
        f = factor[e]
        level = "TRAFFIC_JAM" if f >= 1.8 else ("SLOW" if f >= 1.3 else None)
        if level is None:
            cur = None
            continue
        road = road_at[i]
        if cur is not None and cur.road == road and cur.level == level:
            cur.distance_m += m
        else:
            cur = CongestedSegment(road=road, level=level, distance_m=m)
            out.append(cur)
    return [c for c in out if c.distance_m >= 400]


def _disambiguate(routes: list[Route], shares: list[dict[str, float]]) -> None:
    """Google names alternates by what sets them apart: if two summaries collide,
    prefix the longest road that this route uses and the other does not."""
    for i, r in enumerate(routes):
        clash = [j for j in range(len(routes)) if j != i and routes[j].summary == r.summary]
        if not clash:
            continue
        if i == min([i] + clash):
            continue  # the faster route keeps the plain name
        others = set().union(*(shares[j].keys() for j in clash))
        own = [(k, v) for k, v in shares[i].items() if k not in others and k not in r.summary]
        if own:
            k = max(own, key=lambda kv: kv[1])[0]
            r.summary = f"{k}, {r.summary}"
