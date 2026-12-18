"""Edge-based shortest paths with turn costs, plus alternative routes.

The search runs on the line graph: one search node per directed road edge, one
arc per allowed turn (edge -> next edge at the shared intersection). Arc weight
= intersection/turn cost + travel time of the next edge, so turn restrictions
and turn penalties are exact. scipy's C Dijkstra does the heavy lifting.

Alternatives use the via-node method (as in OSRM / the "choice routing"
literature): run a forward search from the origin and a backward search from
the destination; every edge v gives the best route through v with cost
d_f(v) + d_b(v). We take the cheapest such routes that are not too much
longer than the best, share little with it, and are locally optimal.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass
from datetime import datetime

import numpy as np

from .graph import F_LINK, MOTORWAY, TRUNK, RoadGraph
from .profile import CostModel


@dataclass
class Snap:
    lat: float
    lon: float
    dist_m: float
    edges: list[tuple[int, float]]  # (edge, fraction along edge where the point projects)


@dataclass
class Path:
    edges: list[int]
    cost: float          # routing cost (includes avoidance penalties)
    start_frac: float
    end_frac: float


def traversed_fractions(n_edges: int, start_frac: float, end_frac: float) -> np.ndarray:
    """Share of each path edge actually driven, given where the trip starts and ends.

    One edge: end minus start (once). Longer paths: the remainder of the first
    edge, whole interior edges, and the prefix of the last edge.
    """
    if n_edges == 1:
        return np.array([end_frac - start_frac])
    frac = np.ones(n_edges)
    frac[0] = 1 - start_frac
    frac[-1] = end_frac
    return frac


def slice_polyline(geo: np.ndarray, f0: float, f1: float, k: tuple[float, float]) -> np.ndarray:
    """The part of a (lat, lon) polyline between two length fractions.

    Fractions use the snap convention: distance along the line in the local metric
    projection (lat, lon scaled by `k`) divided by the line's total length. The result
    starts and ends at the interpolated points; original vertices strictly between
    them are kept. If f1 <= f0 the slice is the single point at f0.
    """
    geo = np.asarray(geo, dtype=float)
    xy = geo * np.asarray(k)
    cum = np.r_[0.0, np.cumsum(np.hypot(*np.diff(xy, axis=0).T))]
    total = float(cum[-1])
    if total <= 0:
        return geo[:1].copy()
    d0 = float(np.clip(f0, 0.0, 1.0)) * total
    d1 = max(float(np.clip(f1, 0.0, 1.0)) * total, d0)

    def at(d: float) -> np.ndarray:
        i = int(np.clip(np.searchsorted(cum, d, side="right") - 1, 0, len(cum) - 2))
        seg = cum[i + 1] - cum[i]
        u = 0.0 if seg <= 0 else (d - cum[i]) / seg
        return geo[i] + u * (geo[i + 1] - geo[i])

    eps = 1e-6  # metres: a vertex this close to an end is that end
    inner = geo[(cum > d0 + eps) & (cum < d1 - eps)]
    return np.vstack([at(d0), inner, at(d1)])


def join_parts(parts: list[np.ndarray]) -> list[tuple[float, float]]:
    """Concatenate per-traversal polylines, dropping the repeated point at each join."""
    pts = np.vstack(parts)
    keep = np.r_[True, np.any(np.abs(np.diff(pts, axis=0)) > 1e-9, axis=1)]
    return [(float(a), float(b)) for a, b in pts[keep]]


class Router:
    def __init__(self, g: RoadGraph, model: CostModel | None = None):
        self.g = g
        self.model = model or CostModel(g)
        self._build_turns()
        self._build_snap_index()
        self._cache_key = None

    def with_model(self, model: CostModel) -> "Router":
        """A router for the same graph under another cost model.

        Shares the model-independent structure (turn arcs `t_in`/`t_out`, snap index; read-only)
        and owns everything the model determines: `model`, `turn_route` and the per-query
        weight cache."""
        r = copy.copy(self)
        r.model = model
        r.turn_route = model.turn_costs(r.t_in, r.t_out, routing=True)
        r._cache_key = None
        r.edge_time = r.arc_w = None
        return r

    # ---- static structure
    def _build_turns(self) -> None:
        g = self.g
        order = np.argsort(g.src, kind="stable")
        counts = np.bincount(g.src, minlength=g.n_nodes)
        start = np.concatenate([[0], np.cumsum(counts)])
        e_in = np.arange(g.n_edges)
        v = g.dst[e_in]
        k = counts[v]
        rep_in = np.repeat(e_in, k)
        base = np.repeat(start[v], k)
        offs = np.arange(len(rep_in)) - np.repeat(np.cumsum(k) - k, k)
        rep_out = order[base + offs]
        # drop u-turns onto the same piece unless the node is a dead end
        same_piece = (g.seg_idx[rep_in] == g.seg_idx[rep_out]) & (g.piece_idx[rep_in] == g.piece_idx[rep_out])
        dead_end = np.repeat(k, k) <= 1
        keep = ~same_piece | dead_end
        if g.banned:
            banned = np.array(sorted(g.banned), dtype=np.int64)
            key = rep_in.astype(np.int64) * (g.n_edges + 1) + rep_out
            bkey = banned[:, 0] * (g.n_edges + 1) + banned[:, 1]
            keep &= ~np.isin(key, bkey)
        self.t_in = rep_in[keep].astype(np.int64)
        self.t_out = rep_out[keep].astype(np.int64)
        self.turn_route = self.model.turn_costs(self.t_in, self.t_out, routing=True)

    def _build_snap_index(self) -> None:
        g = self.g
        lat0 = float(np.median(g.node_lat))
        self._k = (110540.0, 111320.0 * np.cos(np.radians(lat0)))
        # vertices of every edge, tagged with edge and vertex index (densified to <= 25 m)
        pts, owner = [], []
        for e in range(g.n_edges):
            geo = g.edge_geom(e)
            if g.length_m[e] > 50 * (len(geo) - 1):  # sparse vertices: add points every ~25 m
                n = int(g.length_m[e] // 25) + 2
                t = np.linspace(0, 1, n)
                d = np.r_[0, np.cumsum(np.hypot(*np.diff(geo, axis=0).T))]
                d = d / max(d[-1], 1e-12)
                geo = np.c_[np.interp(t, d, geo[:, 0]), np.interp(t, d, geo[:, 1])]
            pts.append(geo)
            owner.append(np.full(len(geo), e))
        self._snap_pts = np.concatenate(pts)
        self._snap_owner = np.concatenate(owner)
        xy = np.c_[self._snap_pts[:, 0] * self._k[0], self._snap_pts[:, 1] * self._k[1]]
        from scipy.spatial import cKDTree  # scipy only for the monolithic router, on first use
        self._tree = cKDTree(xy)

    def snap(self, lat: float, lon: float, allow_highway: bool = False, k: int = 64) -> Snap:
        g = self.g
        q = np.array([lat * self._k[0], lon * self._k[1]])
        _, idx = self._tree.query(q, k=min(k, len(self._snap_owner)))
        idx = np.atleast_1d(idx)
        cands = np.unique(self._snap_owner[idx])
        best = None
        for e in cands:
            if not allow_highway and (g.cls[e] <= TRUNK or (g.flags[e] & F_LINK)):
                continue
            geo = g.edge_geom(e)
            xy = np.c_[geo[:, 0] * self._k[0], geo[:, 1] * self._k[1]]
            a, b = xy[:-1], xy[1:]
            ab = b - a
            L2 = np.maximum((ab ** 2).sum(1), 1e-9)
            t = np.clip(((q - a) * ab).sum(1) / L2, 0, 1)
            proj = a + ab * t[:, None]
            d = np.sqrt(((proj - q) ** 2).sum(1))
            i = int(np.argmin(d))
            seglens = np.sqrt(L2)
            along = seglens[:i].sum() + t[i] * seglens[i]
            frac = float(along / max(seglens.sum(), 1e-9))
            p = proj[i]
            key = (round(float(d[i]), 1), g.seg_idx[e], g.piece_idx[e])
            if best is None or d[i] < best[0] - 0.05:
                best = (float(d[i]), g.seg_idx[e], g.piece_idx[e], p)
        if best is None:
            raise ValueError(f"no drivable road near {lat},{lon}")
        dist, seg, piece, p = best
        edges = []
        for e in cands:
            if g.seg_idx[e] == seg and g.piece_idx[e] == piece:
                edges.append(int(e))
        out = []
        for e in edges:
            geo = g.edge_geom(e)
            xy = np.c_[geo[:, 0] * self._k[0], geo[:, 1] * self._k[1]]
            seglens = np.sqrt((np.diff(xy, axis=0) ** 2).sum(1))
            ab = np.diff(xy, axis=0)
            L2 = np.maximum((ab ** 2).sum(1), 1e-9)
            t = np.clip(((p - xy[:-1]) * ab).sum(1) / L2, 0, 1)
            d = np.sqrt(((xy[:-1] + ab * t[:, None] - p) ** 2).sum(1))
            i = int(np.argmin(d))
            frac = float((seglens[:i].sum() + t[i] * seglens[i]) / max(seglens.sum(), 1e-9))
            out.append((e, frac))
        return Snap(lat=float(p[0] / self._k[0]), lon=float(p[1] / self._k[1]), dist_m=dist, edges=out)

    def path_parts(self, p: Path, src: Snap, dst: Snap) -> list[np.ndarray]:
        """(lat, lon) polyline of every traversal of a path, by position.

        Position i is the i-th edge the trip drives (an edge driven twice has two
        positions). The first traversal starts where the trip joins its edge and the
        last ends where it leaves its edge (the exact snapped points), so a path that
        re-enters its starting edge clips each end separately. Interior traversals are
        whole. Route geometry and step geometry are both built from these parts.
        """
        g, edges = self.g, p.edges
        n = len(edges)
        parts = []
        for i, e in enumerate(edges):
            f0 = p.start_frac if i == 0 else 0.0
            f1 = p.end_frac if i == n - 1 else 1.0
            part = slice_polyline(g.edge_geom(e), f0, f1, self._k)
            if i == 0:
                part[0] = (src.lat, src.lon)
            if i == n - 1:
                part[-1] = (dst.lat, dst.lon)
            parts.append(part)
        return parts

    def path_geometry(self, p: Path, src: Snap, dst: Snap) -> list[tuple[float, float]]:
        """(lat, lon) polyline of the driven part of a path.

        The first and last edges are clipped where the trip actually joins and leaves
        them, so the line runs from the exact snapped start to the exact snapped end
        without detours to intersections outside the trip. Interior edges are whole.
        """
        return join_parts(self.path_parts(p, src, dst))

    # ---- per-query weights
    def _weights(self, when: datetime | None, traffic: bool) -> np.ndarray:
        # Cache on exactly what the model reads: local weekday + clock minute of `when`
        # (None = now) and the traffic switch. Traffic off is free flow at any time.
        if traffic:
            when = when or datetime.now()
            key = (when.weekday(), when.hour * 60 + when.minute, True)
        else:
            key = (None, None, False)
        if key != self._cache_key:
            self.edge_time = self.model.edge_times(when, traffic=traffic)
            self.arc_w = self.turn_route + self.edge_time[self.t_out]
            self._cache_key = key
        return self.arc_w

    def search(self, src: Snap, dst: Snap, when: datetime | None, traffic: bool = True,
               alternatives: int = 2, max_stretch: float = 0.3, max_share: float = 0.7,
               override: tuple[np.ndarray, np.ndarray] | None = None):
        """override=(edge_time, arc_weight) replaces the model weights (used by map matching)."""
        g = self.g
        if override is None:
            w = self._weights(when, traffic)
        else:
            self.edge_time, w = override
            self._cache_key = None
        n = g.n_edges
        S, T = n, n + 1
        t = self.edge_time
        # Each origin edge gets its own "start copy" node (n + 2 + i). The virtual source feeds only
        # these copies, never the real edge node, so a trip that starts on edge e is a different search
        # state from one that comes back to e later (a loop). The copy has e's outgoing turns, and a
        # direct arc to the target only when the target is not behind the origin on that same edge.
        # Without the copy, S -> e -> T with ft < fs costs offset + (ft - fs) * t < offset: a negative
        # "suffix" that beats the valid reverse direction.
        src_edges = [int(e) for e, _ in src.edges]
        k = len(src_edges)
        frac_s = {int(e): f for e, f in src.edges}
        frac_t = {int(e): f for e, f in dst.edges}
        offset = float(max(t[e] for e in frac_t)) + 1.0
        rows, cols, wts = [self.t_in, np.full(k, S)], [self.t_out, n + 2 + np.arange(k)], [w, None]
        wts[1] = np.array([(1 - frac_s[e]) * t[e] for e in src_edges])
        for i, e in enumerate(src_edges):
            lo, hi = np.searchsorted(self.t_in, [e, e + 1])  # t_in is sorted by incoming edge
            rows.append(np.full(hi - lo, n + 2 + i))
            cols.append(self.t_out[lo:hi])
            wts.append(w[lo:hi])
            if e in frac_t and frac_t[e] >= frac_s[e]:  # target ahead of origin on the same edge
                rows.append(np.array([n + 2 + i]))
                cols.append(np.array([T]))
                wts.append(np.array([offset - (1 - frac_t[e]) * t[e]]))
        dst_e = np.array(list(frac_t), dtype=np.int64)
        rows.append(dst_e)
        cols.append(np.full(len(dst_e), T))
        wts.append(np.array([offset - (1 - frac_t[int(e)]) * t[e] for e in dst_e]))
        r = np.concatenate(rows)
        c = np.concatenate(cols)
        ww = np.maximum(np.concatenate(wts), 1e-6)  # scipy treats 0 as "no arc"
        N = n + 2 + k
        from scipy.sparse import csr_matrix
        from scipy.sparse.csgraph import dijkstra
        A = csr_matrix((ww, (r, c)), shape=(N, N))
        df, pf = dijkstra(A, directed=True, indices=S, return_predecessors=True)
        if not np.isfinite(df[T]):
            raise ValueError("no route found between origin and destination")
        best_cost = df[T] - offset
        best = self._trace(pf, S, T, n, src_edges)
        paths = [Path(best, best_cost, frac_s[best[0]], frac_t[best[-1]])]
        if alternatives <= 0:
            return paths
        db, pb = dijkstra(A.T.tocsr(), directed=True, indices=T, return_predecessors=True)
        total = df + db - offset
        total[[S, T]] = np.inf
        ok = np.isfinite(total) & (total <= best_cost * (1 + max_stretch))
        cand = np.nonzero(ok)[0]
        cand = cand[np.argsort(total[cand])]
        L = g.length_m
        covered = np.zeros(n, dtype=bool)
        covered[best] = True
        best_len = L[best].sum()
        chosen_sets = [set(best)]
        for v in cand:
            ev = src_edges[v - n - 2] if v >= n + 2 else int(v)
            if covered[ev]:
                continue
            # via path: S..v forward, v..T backward
            head = self._trace(pf, S, v, n, src_edges)
            tail = self._trace(pb, T, v, n, src_edges)[::-1][1:]  # pb is a tree towards T on the transpose
            p = head + tail
            covered[p] = True
            if not p or p[0] not in frac_s or p[-1] not in frac_t:
                continue
            if len(set(p)) != len(p):
                continue
            pl = L[p].sum()
            share_best = L[list(set(p) & chosen_sets[0])].sum() / min(pl, best_len)
            if share_best > max_share:
                continue
            if any(L[list(set(p) & s)].sum() / pl > 0.9 for s in chosen_sets[1:]):
                continue
            # forward distance of each path edge; the first edge is the origin's start copy
            nodes = [n + 2 + src_edges.index(p[0])] + p[1:]
            if not self._locally_optimal(p, df[nodes], best_cost):
                continue
            paths.append(Path(p, float(total[v]), frac_s[p[0]], frac_t[p[-1]]))
            chosen_sets.append(set(p))
            if len(paths) > alternatives:
                break
        return paths

    def _locally_optimal(self, p, dfp, best_cost, frac: float = 0.25) -> bool:
        """T-test: the detour around the via point must itself be a shortest path.

        Checks that a stretch of ~frac*best_cost on both sides of the via node is
        optimal by comparing forward distances, which rules out silly loops.
        """
        if not np.all(np.isfinite(dfp)):
            return False
        # accumulated cost along the path vs optimal distance to each edge
        acc = np.concatenate([[dfp[0]], dfp[0] + np.cumsum(self._step_costs(p))])
        excess = acc - dfp
        window = frac * best_cost
        # allow small slack (2 percent of the window); excess must grow only after the plateau
        mid = int(np.argmax(acc >= acc[-1] / 2)) if len(acc) else 0
        lo = int(np.searchsorted(acc, acc[mid] - window))
        return float(excess[mid] - excess[lo]) <= 0.02 * window + 1.0

    def _step_costs(self, p) -> np.ndarray:
        if len(p) < 2:
            return np.zeros(0)
        e_in = np.array(p[:-1])
        e_out = np.array(p[1:])
        return self.model.turn_costs(e_in, e_out, routing=True) + self.edge_time[e_out]

    @staticmethod
    def _trace(pred, s: int, t: int, n_edges: int, src_edges: list[int]) -> list[int]:
        """Edge ids on the predecessor chain s -> t; start-copy nodes map back to their edge."""
        out = []
        v = t
        while v != s and v >= 0:
            if v >= n_edges + 2:
                out.append(src_edges[v - n_edges - 2])
            elif v < n_edges:
                out.append(int(v))
            v = pred[v]
        return out[::-1]

    # ---- reporting
    def path_times(self, p: Path) -> tuple[np.ndarray, np.ndarray]:
        """Per-edge travel seconds and the turn seconds spent entering each edge (real time, no penalties)."""
        e = np.array(p.edges)
        t = self.edge_time[e] * traversed_fractions(len(e), p.start_frac, p.end_frac)
        turns = np.zeros(len(e))
        if len(e) > 1:
            turns[1:] = self.model.turn_costs(e[:-1], e[1:], routing=False)
        return t, turns

    def path_free_times(self, p: Path) -> np.ndarray:
        e = np.array(p.edges)
        return self.model.free_time[e] * traversed_fractions(len(e), p.start_frac, p.end_frac)
