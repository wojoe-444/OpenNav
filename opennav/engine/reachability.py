"""Where can a car get to (or come from) within a time budget? Road geometry stamped with elapsed seconds.

`reachable_edges(engine, origin, departure, max_seconds)` runs ONE bounded, turn-aware Dijkstra from
the origin (or, with `direction="inbound"`, towards it on the reversed graph) and returns the driven
road geometry as vectorized chunks of polyline segments:

    (N, 6) float64 rows  [lat1, lon1, seconds1, lat2, lon2, seconds2]

Each row is one piece of one polyline of a directed road traversal, oriented in increasing elapsed
time (`seconds1 <= seconds2`), so rows can be drawn directly as a time-coloured line layer. Within a
traversal the rows follow the polyline in order. Traversals are ordered by the elapsed time at which
they begin, and chunks are consecutive slices of that order.

* outbound: seconds = driving time from the origin to that point. The line is drawn in travel direction.
* inbound:  seconds = driving time from that point to the origin. The line is drawn against travel
  direction (from the origin outwards), so seconds still increase along it.

The search is exactly the one `Router.search` runs, so costs agree with it to float precision:

* the same road snap (`router.snap`), including both directions of the snapped road piece and a
  partial first edge (outbound) or last edge (inbound);
* the same turn arcs (`router.t_in`/`t_out`: turn restrictions and u-turn rules) and the same turn and
  intersection delays (`router.turn_route`, which include the routing-only avoidance penalty for
  entering a restricted road, so "seconds" are routing seconds, as `Route` search costs are);
* the same edge times: `model.edge_times(departure, traffic)`. With traffic the model reads only the
  local weekday and clock minute of `departure`, like the router's own cache key; `traffic=False` is
  free flow at any time;
* the origin's own edge is split in two search states, as in `Router.search`: a start copy that drives
  from the snapped point to the end of the edge, and the ordinary edge node that is only reached by
  coming back around. The latter is what makes the part of the origin's edge behind the origin
  reachable (a loop). Inbound is the mirror image.

Where the same stretch of road is reachable both directly and around a loop, only the earlier (shorter)
traversal is emitted: the ordinary node of an origin edge is clipped to the part the start copy cannot
reach. Every road point therefore appears under each directed edge at most once, with its best time.

Nothing is cached or mutated on the engine, router, model or graph: weights are computed locally per
call (an `Engine` can be shared by threads). Cost per call: one `edge_times`, one sparse matrix build and
one Dijkstra bounded by `max_seconds` over the graph's directed edges, plus work proportional to what is
reachable. Validation and the search run when you call; the returned iterator only formats geometry.
"""
from __future__ import annotations

import math
from datetime import datetime
from typing import Iterator

import numpy as np
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import dijkstra

from .summary import _point

DIRECTIONS = ("outbound", "inbound")
CHUNK_TRAVERSALS = 50_000
_MIN_ARC = 1e-6  # scipy treats an explicit 0 as "no arc"; Router.search floors the same way


def reachable_edges(engine, origin: tuple[float, float], departure: datetime, max_seconds: float, *,
                    direction: str = "outbound", traffic: bool = True,
                    chunk_traversals: int = CHUNK_TRAVERSALS) -> Iterator[np.ndarray]:
    """Iterator of (N, 6) float64 arrays [lat1, lon1, seconds1, lat2, lon2, seconds2], see module doc.

    `origin` is (lat, lon); `departure` a timezone-aware datetime (its local wall clock and weekday
    drive the traffic model). Roads further than `max_seconds` are cut at the exact interpolated point
    where the budget runs out. Raises ValueError (at call time, not at first `next`) for bad input or an
    origin with no drivable road nearby (the router's snap error).
    """
    if direction not in DIRECTIONS:
        raise ValueError(f"direction must be one of {DIRECTIONS}, got {direction!r}")
    if not isinstance(departure, datetime) or departure.tzinfo is None or departure.utcoffset() is None:
        raise ValueError(f"departure must be a datetime with an explicit UTC offset, got {departure!r}")
    try:
        cutoff = float(max_seconds)
    except (TypeError, ValueError):
        raise ValueError(f"max_seconds must be a positive finite number, got {max_seconds!r}") from None
    if not math.isfinite(cutoff) or cutoff <= 0:
        raise ValueError(f"max_seconds must be a positive finite number, got {max_seconds!r}")
    if int(chunk_traversals) < 1:
        raise ValueError("chunk_traversals must be at least 1")
    lat, lon = _point("origin", origin)

    router = engine.router
    g = router.g
    snap = router.snap(lat, lon)
    edge_time = router.model.edge_times(departure, traffic=traffic)  # fresh array: ours alone
    if direction == "outbound":
        spec = _outbound(router, g, snap, edge_time, cutoff)
    else:
        spec = _inbound(router, g, snap, edge_time, cutoff)
    return _chunks(g, router._k, edge_time, spec, direction == "inbound", int(chunk_traversals))


# A set of traversals, one entry per directed-edge traversal to draw. In the traversal's own oriented
# parameter u in [0, 1] (u = fraction along the edge outbound, 1 - fraction inbound; always the direction
# of increasing time), elapsed seconds are  tb + (u - ub) * edge_time[edge].
class _Traversals:
    def __init__(self, edge, ua, uz, tb, ub):
        self.edge = np.asarray(edge, dtype=np.int64)
        self.ua, self.uz = np.asarray(ua, float), np.asarray(uz, float)
        self.tb, self.ub = np.asarray(tb, float), np.asarray(ub, float)

    @staticmethod
    def join(parts: list["_Traversals"]) -> "_Traversals":
        return _Traversals(*(np.concatenate([getattr(p, f) for p in parts])
                             for f in ("edge", "ua", "uz", "tb", "ub")))


def _clip(edge, ua, uz, tb, ub, tt, cutoff) -> _Traversals:
    """Cut each traversal where its elapsed time reaches `cutoff`, and drop empty ones."""
    uz = np.minimum(uz, ub + (cutoff - tb) / tt)
    keep = uz > ua
    return _Traversals(edge[keep], ua[keep], uz[keep], tb[keep], ub[keep])


def _outbound(router, g, snap, t: np.ndarray, cutoff: float) -> _Traversals:
    n = g.n_edges
    src_edges = np.array([int(e) for e, _ in snap.edges], dtype=np.int64)
    fs = np.array([float(f) for _, f in snap.edges])
    k = len(src_edges)
    # Distance D[e] = elapsed seconds at the START of edge e (after the turn into it), so the search can
    # be bounded by `cutoff` exactly. Arc u -> v costs turn(u, v) + time(u): the same totals as
    # Router.search's "turn + time(v)" arcs, shifted by one edge. Node n + i is the start copy of the
    # i-th origin edge: it begins mid-edge, so its outgoing arcs carry only the rest of that edge.
    t_in, t_out = router.t_in, router.t_out
    rows, cols, wts = [t_in], [t_out], [router.turn_route + t[t_in]]
    for i, e in enumerate(src_edges):
        lo, hi = np.searchsorted(t_in, [e, e + 1])
        rows.append(np.full(hi - lo, n + i))
        cols.append(t_out[lo:hi])
        wts.append(router.turn_route[lo:hi] + (1.0 - fs[i]) * t[e])
    A = csr_matrix((np.maximum(np.concatenate(wts), _MIN_ARC), (np.concatenate(rows), np.concatenate(cols))),
                   shape=(n + k, n + k))
    D = dijkstra(A, directed=True, indices=n + np.arange(k), min_only=True, limit=cutoff)[:n]
    reached = np.nonzero(D < cutoff)[0]
    ua = np.zeros(len(reached))
    uz = np.ones(len(reached))
    tb = D[reached]
    # the ordinary node of an origin edge adds only the part behind the origin (the copy covers the rest)
    clipped = {int(e): float(f) for e, f in zip(src_edges, fs)}
    for j in np.nonzero(np.isin(reached, src_edges))[0]:
        uz[j] = clipped[int(reached[j])]
    loops = _clip(reached, ua, uz, tb, np.zeros(len(reached)), t[reached], cutoff)
    copies = _clip(src_edges, fs, np.ones(k), np.zeros(k), fs, t[src_edges], cutoff)
    return _Traversals.join([loops, copies])


def _inbound(router, g, snap, t: np.ndarray, cutoff: float) -> _Traversals:
    n = g.n_edges
    dst_edges = np.array([int(e) for e, _ in snap.edges], dtype=np.int64)
    ft = np.array([float(f) for _, f in snap.edges])
    # The reversed search from a virtual target T = n. h[e] = seconds from the END of edge e to the
    # origin; arcs are Router.search's (turn + time(next)), transposed. T -> e carries the same
    # "offset - unused tail" weight as there, so the origin edge's last, partial edge is exact.
    offset = float(t[dst_edges].max()) + 1.0
    t_in, t_out = router.t_in, router.t_out
    hop = np.maximum(offset - (1.0 - ft) * t[dst_edges], _MIN_ARC)
    rows = np.concatenate([t_out, np.full(len(dst_edges), n)])
    cols = np.concatenate([t_in, dst_edges])
    w = np.maximum(np.concatenate([router.turn_route + t[t_out], hop]), _MIN_ARC)
    A = csr_matrix((w, (rows, cols)), shape=(n + 1, n + 1))
    db = dijkstra(A, directed=True, indices=n, limit=offset + cutoff)[:n]
    h = db - offset  # negative only on the origin's own edges (their "unused tail")
    is_dst = np.zeros(n, dtype=bool)
    is_dst[dst_edges] = True
    reached = np.nonzero(np.isfinite(h) & ~is_dst & (h < cutoff))[0]
    z = np.zeros(len(reached))
    parts = [_clip(reached, z, z + 1.0, h[reached], z, t[reached], cutoff)]
    # origin edges: drive up to the origin directly (positions behind it, u in [1 - ft, 1]), or leave
    # the edge, come back around and arrive from its start (the part ahead of the origin, u in [0, 1 - ft])
    for e, f in zip(dst_edges, ft):
        lo, hi = np.searchsorted(t_in, [e, e + 1])
        around = float(np.min(router.turn_route[lo:hi] + t[t_out[lo:hi]] + h[t_out[lo:hi]], initial=np.inf))
        one = np.ones(1)
        parts.append(_clip(np.array([e]), one - f, one, np.zeros(1), one - f, t[[e]], cutoff))
        if around < cutoff:
            parts.append(_clip(np.array([e]), np.zeros(1), one - f, np.full(1, around), np.zeros(1),
                               t[[e]], cutoff))
    return _Traversals.join(parts)


def _chunks(g, k, t: np.ndarray, tr: _Traversals, inbound: bool, size: int) -> Iterator[np.ndarray]:
    start = tr.tb + (tr.ua - tr.ub) * t[tr.edge]
    order = np.argsort(start, kind="stable")
    for lo in range(0, len(order), size):
        sel = order[lo:lo + size]
        rows = _segments(g, k, t, tr.edge[sel], tr.ua[sel], tr.uz[sel], tr.tb[sel], tr.ub[sel], inbound)
        if len(rows):
            yield rows


def _segments(g, k, t, edge, ua, uz, tb, ub, inbound: bool) -> np.ndarray:
    """(N, 6) rows for a batch of traversals: their polylines cut to [ua, uz], one row per polyline segment."""
    m = len(edge)
    nseg = (g.geom_off[edge + 1] - g.geom_off[edge] - 1).astype(np.int64)
    total = int(nseg.sum())
    trav = np.repeat(np.arange(m), nseg)
    first = np.cumsum(nseg) - nseg
    j = np.arange(total) - first[trav]  # segment number in travel (increasing time) order
    base = g.geom_off[edge][trav]
    # vertex indices of the segment's start (a) and end (b) in increasing-time orientation
    if inbound:
        ia, ib = base + nseg[trav] - j, base + nseg[trav] - 1 - j
    else:
        ia, ib = base + j, base + j + 1
    A, B = g.geom[ia], g.geom[ib]
    seg = np.hypot((B[:, 0] - A[:, 0]) * k[0], (B[:, 1] - A[:, 1]) * k[1])
    cum = np.cumsum(seg) - seg
    cum = cum - cum[first][trav]  # metres along the traversal before this segment (every edge has >= 1 segment)
    length = np.bincount(trav, weights=seg, minlength=m)
    with np.errstate(divide="ignore", invalid="ignore"):
        u0 = cum / length[trav]
        u1 = (cum + seg) / length[trav]
        lo = np.maximum(u0, ua[trav])
        hi = np.minimum(u1, uz[trav])
        ok = (seg > 0) & (hi > lo)
        a = (lo - u0) / (u1 - u0)
        b = (hi - u0) / (u1 - u0)
    ok &= np.isfinite(a) & np.isfinite(b)
    A, B, a, b, lo, hi, trav = A[ok], B[ok], a[ok, None], b[ok, None], lo[ok], hi[ok], trav[ok]
    p, q = A + a * (B - A), A + b * (B - A)
    tt = t[edge][trav]
    out = np.empty((len(trav), 6))
    out[:, 0:2], out[:, 3:5] = p, q
    out[:, 2] = tb[trav] + (lo - ub[trav]) * tt
    out[:, 5] = tb[trav] + (hi - ub[trav]) * tt
    return out
