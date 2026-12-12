"""OpenNav's own router as a provider: OpenStreetMap roads (via Overture Maps),
turn-aware routing, a time-of-day traffic model, Google-style guidance.

Origin/destination: "lat,lon", or an address resolved by `opennav.geocode`
(Overture address points in the local data dir). Fully offline: road and address
data are downloaded only by the explicit `opennav data build` command, and a
missing region or address file is an error naming that command, never a fetch.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any, Callable

import numpy as np

from .. import polyline, traffic
from ..models import CongestedSegment, Route, RouteRequest, RouteResult, Step
from .base import ProviderError, RoutingProvider


def parse_latlon(text: str) -> tuple[float, float] | None:
    """Parse a "lat,lon" pair. Returns None when `text` is not two numbers (so it
    is treated as an address); raises ProviderError when it is a numeric pair that
    cannot be a coordinate (NaN, infinity, or outside +-90 / +-180)."""
    try:
        lat, lon = (float(p) for p in text.split(","))
    except ValueError:
        return None
    if not (math.isfinite(lat) and math.isfinite(lon)):
        raise ProviderError(f"invalid coordinates {text!r}: latitude and longitude must be finite numbers")
    if not -90.0 <= lat <= 90.0:
        raise ProviderError(f"invalid coordinates {text!r}: latitude {lat:g} is outside -90 to 90")
    if not -180.0 <= lon <= 180.0:
        raise ProviderError(f"invalid coordinates {text!r}: longitude {lon:g} is outside -180 to 180")
    return lat, lon


class OpenNavProvider(RoutingProvider):
    name = "opennav"
    stores_responses = False  # our own answers are recomputed, never stored as ground truth
    online = False  # local road graph and local address points only; nothing leaves the machine

    def __init__(self, region: str | None = None, alternatives: int = 2, traffic_model: bool = True,
                 params=None, geocoder=None, clock: Callable[[], datetime] | None = None):
        self._clock = clock or datetime.now  # local wall clock, as the traffic model reads it
        self.region = region
        self.n_alternatives = alternatives
        self.traffic_model = traffic_model
        self.params = params
        self._geocoder = geocoder

    # ---- geocoding
    def resolve(self, text: str) -> tuple[float, float]:
        ll = parse_latlon(text)
        if ll is not None:
            return ll
        if self._geocoder is None:
            from ..geocode import OvertureGeocoder
            self._geocoder = OvertureGeocoder()
        hit = self._geocoder.geocode(text)
        if hit is None:
            missing = getattr(self._geocoder, "missing_address_data", lambda: [])()
            if missing and len(missing) == len(getattr(self._geocoder, "regions", missing)):
                cmds = " or ".join(f"`opennav data build --region {r} --addresses`" for r in missing)
                raise ProviderError(
                    f"cannot geocode {text!r}: no local address data (run {cmds} once to download "
                    "address points; geocoding never goes online), or pass 'lat,lon' instead")
            raise ProviderError(f"could not geocode {text!r} from local address points; pass 'lat,lon' instead")
        return hit

    def engine(self, points):
        from ..data.regions import region_for
        from ..engine import Engine
        eng = Engine.load(self.region or region_for(points))
        # Custom parameters get their own cached engine (never the shared default one).
        return eng if self.params is None else eng.with_params(self.params)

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
        from ..engine.search import join_parts, traversed_fractions
        g, router = eng.graph, eng.router
        try:
            s = router.snap(*o)
            t = router.snap(*d)
        except ValueError as e:
            raise ProviderError(str(e)) from None
        n_alt = self.n_alternatives if request.alternatives else 0
        # "now" is resolved once so routing and congestion labels share one departure
        departure = request.departure or self._clock()
        try:
            paths = router.search(s, t, departure, traffic=self.traffic_model, alternatives=n_alt)
        except ValueError as e:
            raise ProviderError(str(e)) from None
        guide = Guidance(g)
        factor = eng.model.traffic_factor(departure) if self.traffic_model else None
        routes, run_lists = [], []
        for p in paths:
            times, turns = router.path_times(p)
            free = router.path_free_times(p)
            lengths = g.length_m[p.edges] * traversed_fractions(len(p.edges), p.start_frac, p.end_frac)
            edge_t = times + turns
            edge_static = free + turns
            side = destination_side(g, p.edges[-1], d[0], d[1], t.lat, t.lon)
            parts = router.path_parts(p, s, t)
            steps = guide.steps(p.edges, edge_t, edge_static, lengths, dest_side=side, parts=parts)
            runs = guide.last_runs
            total = float(lengths.sum())
            summary, shares = guide.summary(runs, total)
            geom = join_parts(parts)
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
    """Congested stretches of a path, in meters actually driven.

    `lengths[i]` is the clipped length of traversal `i` (so a partly driven first or
    last edge counts only what is driven, and a repeated edge counts each time).
    A traversal below the SLOW threshold ends the current stretch; adjacent slow
    traversals merge only when the road and level both agree. Stretches shorter than
    400 m are dropped after merging.
    """
    # Road name per traversal, by position: an edge repeated on the path can sit on
    # different roads each time, so a per-edge lookup would be ambiguous.
    roads: list[str | None] = [r.label or None for r in runs for _ in r.edges]
    if len(roads) != len(edges):
        roads = [None] * len(edges)
    out: list[CongestedSegment] = []
    cur: CongestedSegment | None = None
    for i, e in enumerate(edges):
        length = float(lengths[i])
        if length <= 0:
            continue  # nothing driven here; neither extends nor breaks a stretch
        f = factor[e]
        level = "TRAFFIC_JAM" if f >= 1.8 else ("SLOW" if f >= 1.3 else None)
        if level is None:
            cur = None
            continue
        if cur is not None and cur.road == roads[i] and cur.level == level:
            cur.distance_m += length
        else:
            cur = CongestedSegment(road=roads[i], level=level, distance_m=length)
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
