"""Apply a private `opennav.overlay.TrafficOverlay` to an engine without changing the engine.

`overlay_engine(engine, overlay, departure)` returns a lightweight *view*: the same immutable
road graph and the same read-only router structure (turn arcs, snap index), with its own cost
model wrapper, its own per-query weights and, when closures are in force, its own filtered copy
of the turn arcs. Nothing is written to `engine`, `engine.model`, `engine.router`, the
per-region engine cache or `params.json`, so a shared engine keeps answering every other
caller exactly as before (tests/test_private_overlay.py checks this array by array).

Cost per view: resolving `Road(at=...)` entries snaps each point once (`OverlayIndex.build`;
reuse the index for many queries), one O(edges) pass per departure for edge times, as for any
query, and an O(turn arcs) mask only when a closure is active. No extra graph copy is made.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime

import numpy as np

from .graph import RoadGraph, bearing
from .search import Path, Router, Snap, traversed_fractions


def graph_fingerprint(g: RoadGraph) -> str:
    """Identity of one graph build, for overlays that name edges by id."""
    h = hashlib.sha256()
    h.update(np.array([g.n_nodes, g.n_edges], dtype=np.int64).tobytes())
    for a in (g.src, g.dst):
        h.update(np.ascontiguousarray(a, dtype=np.int64).tobytes())
    h.update(np.round(np.asarray(g.length_m, dtype=float), 1).tobytes())
    return "g1:" + h.hexdigest()[:24]


def _angle_diff(a, b):
    return np.abs((np.asarray(a) - b + 540.0) % 360.0 - 180.0)


class OverlayIndex:
    """An overlay's entries resolved to edge-id arrays on one graph (built once, reused)."""

    def __init__(self, g: RoadGraph, overlay, edges: list[np.ndarray]):
        self.g, self.overlay, self.edges = g, overlay, edges

    @classmethod
    def build(cls, engine, overlay) -> "OverlayIndex":
        from ..overlay import OverlayError
        g, router = engine.graph, engine.router
        fp = None
        resolved = []
        for i, entry in enumerate(overlay.entries):
            road = entry.road
            if road.edges:
                if fp is None:
                    fp = graph_fingerprint(g)
                if overlay.graph_fingerprint != fp:
                    raise OverlayError(
                        f"entry {i} names edge ids, but the overlay's graph_fingerprint "
                        f"{overlay.graph_fingerprint!r} is not this graph's ({fp!r}); edge ids change "
                        "between builds, so use Road(at=(lat, lon)) or re-pin the overlay")
                e = np.array(road.edges, dtype=np.int64)
                if (e < 0).any() or (e >= g.n_edges).any():
                    raise OverlayError(f"entry {i}: edge ids outside 0..{g.n_edges - 1}")
            else:
                try:
                    snap = router.snap(road.at[0], road.at[1], allow_highway=True)
                except ValueError:
                    raise OverlayError(f"entry {i}: no road near {road.at}") from None
                if snap.dist_m > road.max_snap_m:
                    raise OverlayError(f"entry {i}: nearest road to {road.at} is {snap.dist_m:.0f} m away "
                                       f"(more than max_snap_m={road.max_snap_m:g})")
                e = np.array(sorted(int(x) for x, _ in snap.edges), dtype=np.int64)
                if road.heading_deg is not None:
                    geo = [g.edge_geom(x) for x in e]
                    head = np.array([float(bearing(p[0, 0], p[0, 1], p[-1, 0], p[-1, 1])) for p in geo])
                    e = e[_angle_diff(head, road.heading_deg) <= 45.0]
                    if not len(e):
                        raise OverlayError(f"entry {i}: no direction of the road at {road.at} runs within "
                                           f"45 degrees of heading {road.heading_deg:g}")
            resolved.append(np.unique(e))
        return cls(g, overlay, resolved)

    # ---- per-departure evaluation
    def closed(self, when: datetime | None) -> np.ndarray:
        from ..overlay import Closure
        mask = np.zeros(self.g.n_edges, dtype=bool)
        for i, e in self.overlay.active(when):
            if isinstance(e, Closure):
                mask[self.edges[i]] = True
        return mask

    def apply(self, t: np.ndarray, when: datetime | None, traffic: bool, *, costs: bool = True,
              only: int | None = None) -> np.ndarray:
        """Edge seconds `t` (from the shared model, not modified) with the active entries applied.
        `only`: apply just that entry index (used to attribute a route's change per entry)."""
        from ..overlay import SpeedObservation, TimeCost
        out = np.array(t, dtype=float, copy=True)
        active = [(i, e) for i, e in self.overlay.active(when) if only is None or i == only]
        if traffic:
            obs = [(i, e) for i, e in active if isinstance(e, SpeedObservation)]
            if obs:
                tsum = np.zeros(len(out))
                wsum = np.zeros(len(out))
                for i, e in obs:
                    ed = self.edges[i]
                    np.add.at(tsum, ed, e.samples * self.g.length_m[ed] / (e.speed_kph / 3.6))
                    np.add.at(wsum, ed, e.samples)
                m = wsum > 0
                out[m] = tsum[m] / wsum[m]
        if costs:
            tcs = [(i, e) for i, e in active if isinstance(e, TimeCost)]
            if tcs:
                mult = np.ones(len(out))
                add = np.zeros(len(out))
                for i, e in tcs:
                    np.multiply.at(mult, self.edges[i], e.multiplier)
                    np.add.at(add, self.edges[i], e.extra_s)
                out = out * mult + add
        return out


class OverlayCostModel:
    """The shared `CostModel` seen through an overlay. Read-only delegation: every attribute not
    overridden here is the base model's; nothing is ever assigned on the base model."""

    def __init__(self, base, index: OverlayIndex):
        self.base, self.index = base, index

    def __getattr__(self, name):
        return getattr(self.base, name)

    def edge_times(self, when: datetime | None, traffic: bool = True) -> np.ndarray:
        when = when or datetime.now()
        return self.index.apply(self.base.edge_times(when, traffic=traffic), when, traffic)

    def traffic_factor(self, when: datetime | None) -> np.ndarray:
        """Congestion factor for labels: observations only (custom time costs are not traffic)."""
        when = when or datetime.now()
        return self.index.apply(self.base.edge_times(when, traffic=True), when, True, costs=False) / self.base.free_time


class OverlayRouter(Router):
    """A `Router` view: shares the base router's static structure, owns its weights and, when
    roads are closed, a filtered copy of the turn arcs (arcs into or out of a closed edge)."""

    @classmethod
    def view(cls, base: Router, model: OverlayCostModel, closed: np.ndarray) -> "OverlayRouter":
        r = cls.__new__(cls)
        r.__dict__.update(base.__dict__)  # shared, read-only: g, t_in/t_out, snap index
        r.model = model
        r.closed = closed
        if closed.any():
            keep = ~(closed[base.t_in] | closed[base.t_out])
            r.t_in, r.t_out, r.turn_route = base.t_in[keep], base.t_out[keep], base.turn_route[keep]
        r._cache_key = None
        r.edge_time = r.arc_w = None
        r.last_paths = []
        return r

    def _weights(self, when: datetime | None, traffic: bool) -> np.ndarray:
        # Overlay windows can be date-bound (snapshots, closures), so key on the full minute.
        when = when or datetime.now()
        key = (when.replace(second=0, microsecond=0, tzinfo=None), traffic)
        if key != self._cache_key:
            self.edge_time = self.model.edge_times(when, traffic=traffic)
            self.arc_w = self.turn_route + self.edge_time[self.t_out]
            self._cache_key = key
        return self.arc_w

    def _open(self, s: Snap, what: str) -> Snap:
        edges = [(e, f) for e, f in s.edges if not self.closed[e]]
        if not edges:
            raise ValueError(f"the {what} is on a road closed by the private overlay")
        return Snap(s.lat, s.lon, s.dist_m, edges)

    def search(self, src: Snap, dst: Snap, when, traffic: bool = True, alternatives: int = 2, **kw):
        if kw.get("override") is not None:
            raise ValueError("overlay views do not support weight overrides")
        paths = super().search(self._open(src, "origin"), self._open(dst, "destination"), when,
                               traffic=traffic, alternatives=alternatives, **kw)
        self.last_paths = paths
        return paths


@dataclass
class OverlayView:
    """What `OpenNavProvider.route_points` needs from an engine (graph, model, router), with the
    overlay applied, plus the base engine for side-by-side estimates."""

    graph: RoadGraph
    model: OverlayCostModel
    router: OverlayRouter
    base: object
    index: OverlayIndex

    def _times(self, p: Path, t: np.ndarray) -> float:
        e = np.array(p.edges)
        turns = self.base.model.turn_costs(e[:-1], e[1:], routing=False).sum() if len(e) > 1 else 0.0
        return float((t[e] * traversed_fractions(len(e), p.start_frac, p.end_frac)).sum() + turns)

    def base_duration(self, p: Path, when: datetime, traffic: bool) -> float:
        """Seconds for path `p` under the shared model alone (no overlay)."""
        return self._times(p, self.base.model.edge_times(when, traffic=traffic))

    def applied(self, p: Path, when: datetime, traffic: bool):
        """Per active entry that touches `p`: edges driven and the seconds it alone changes."""
        from ..overlay import AppliedEntry, Closure, SpeedObservation, TimeCost
        base_t = self.base.model.edge_times(when, traffic=traffic)
        base_s = self._times(p, base_t)
        on = set(p.edges)
        out = []
        for i, e in self.index.overlay.active(when):
            if isinstance(e, Closure):
                continue
            n = sum(1 for x in self.index.edges[i] if int(x) in on)
            if not n or (isinstance(e, SpeedObservation) and not traffic):
                continue
            alone = self._times(p, self.index.apply(base_t, when, traffic, only=i))
            kind = "speed" if isinstance(e, SpeedObservation) else "time_cost" if isinstance(e, TimeCost) else "?"
            out.append(AppliedEntry(i, kind, e.provenance, n, alone - base_s))
        return out


def overlay_engine(engine, overlay, departure: datetime | None, index: OverlayIndex | None = None) -> OverlayView:
    """A view of `engine` with `overlay` applied for trips leaving at `departure` (local time).

    Closures are fixed at the departure; observations and time costs follow the clock as the
    query's weights are computed. Pass a prebuilt `index` to skip re-resolving the roads."""
    index = index or OverlayIndex.build(engine, overlay)
    if index.g is not engine.graph:
        raise ValueError("the overlay index was built for a different graph")
    model = OverlayCostModel(engine.model, index)
    router = OverlayRouter.view(engine.router, model, index.closed(departure or datetime.now()))
    return OverlayView(engine.graph, model, router, engine, index)
