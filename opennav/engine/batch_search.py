"""One forward search shared by several trips that leave the same origin at the same time (#59).

`route_summary` (#55) pays for a full graph build and a Dijkstra run per trip. When a batch holds
many trips from one origin whose departures read the same traffic weights, the forward search is
identical for all of them: only the final hop onto the destination's edges differs. This module
builds that search once and then reads each destination off the resulting shortest-path tree.

Parity is strict, and it is guaranteed by refusing, not by hoping. A trip gets a shared result only
when its answer is provably the one `route_summary` would return, and `None` (so: "run
`route_summary` for this trip instead") otherwise:

* a destination that snaps onto an edge the origin also snaps onto (the single-search code adds
  special same-edge arcs there);
* two destination edges whose total costs are within `TIE_TOLERANCE` seconds of each other;
* any node on the chosen path that another predecessor reaches at the same cost within the
  tolerance (a tie scipy would break by heap order, which the single search and this one need not
  share);
* a snap failure, an unreachable destination, or anything unexpected.

Without ties the shortest path is unique, so every correct search returns the same edges, and the
distance and ETA are then computed from them with the very same code `route_summary` uses.

This relies on `Router` internals (`_weights`, `_trace`, `t_in`/`t_out`, `edge_time`). If they are
missing, `supported()` is False and callers simply route trip by trip.
"""
from __future__ import annotations

from datetime import datetime

import numpy as np
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import dijkstra

from .search import Path, traversed_fractions

# Seconds. Float error in a path cost is ~1e-10 s; real alternatives that close are ties for our purposes.
TIE_TOLERANCE = 1e-6

Result = tuple  # (distance_m, duration_s)


def weights_key(when: datetime) -> tuple[int, int]:
    """What the traffic model reads from a departure: local weekday and clock minute.

    Mirrors the cache key in `Router._weights`; tests assert the two stay in step."""
    return when.weekday(), when.hour * 60 + when.minute


def supported(engine) -> bool:
    r = getattr(engine, "router", None)
    return all(hasattr(r, a) for a in ("_weights", "_trace", "t_in", "t_out", "snap", "path_times")) \
        and hasattr(getattr(engine, "graph", None), "length_m")


def shared_origin_summaries(engine, origin: tuple[float, float], departure: datetime,
                            destinations: list[tuple[float, float]]) -> list[Result | None]:
    """(distance_m, duration_s) for each destination, or None where the caller must fall back.

    `departure` is any one of the group's departures; all of them share `weights_key`. Inputs are
    expected to be validated already (finite, in range, timezone-aware), as `opennav.batch` does.
    """
    out: list[Result | None] = [None] * len(destinations)
    try:
        router, g = engine.router, engine.graph
        src = router.snap(*origin)
        w = router._weights(departure, True)
        t = router.edge_time
        n = g.n_edges
        S = n
        src_edges = [int(e) for e, _ in src.edges]
        frac_s = {int(e): f for e, f in src.edges}
        k = len(src_edges)
        # The arcs `Router.search` builds, minus everything that depends on the destination.
        rows, cols, wts = [router.t_in, np.full(k, S)], [router.t_out, n + 2 + np.arange(k)], \
            [w, np.array([(1 - frac_s[e]) * t[e] for e in src_edges])]
        for i, e in enumerate(src_edges):
            lo, hi = np.searchsorted(router.t_in, [e, e + 1])
            rows.append(np.full(hi - lo, n + 2 + i))
            cols.append(router.t_out[lo:hi])
            wts.append(w[lo:hi])
        N = n + 2 + k
        A = csr_matrix((np.maximum(np.concatenate(wts), 1e-6), (np.concatenate(rows), np.concatenate(cols))),
                       shape=(N, N))
        df, pf = dijkstra(A, directed=True, indices=S, return_predecessors=True)
        A_in = None  # the same arcs by target node, for the tie check; built on first use
        for i, d in enumerate(destinations):
            try:
                dst = router.snap(*d)
                frac_t = {int(e): f for e, f in dst.edges}
                if any(e in frac_s for e in frac_t):
                    continue
                offset = float(max(t[e] for e in frac_t)) + 1.0
                dst_e = np.array(list(frac_t), dtype=np.int64)
                hop = np.maximum(np.array([offset - (1 - frac_t[int(e)]) * t[e] for e in dst_e]), 1e-6)
                cost = df[dst_e] + hop
                finite = np.isfinite(cost)
                if not finite.any():
                    continue
                order = np.argsort(cost)
                if finite.sum() > 1 and cost[order[1]] - cost[order[0]] <= TIE_TOLERANCE:
                    continue
                best_e = int(dst_e[order[0]])
                chain = _chain(pf, S, best_e)
                if A_in is None:
                    A_in = A.tocsc()
                if _has_tie(A_in, df, pf, chain):
                    continue
                edges = router._trace(pf, S, best_e, n, src_edges)
                if not edges or edges[0] not in frac_s or edges[-1] not in frac_t:
                    continue
                path = Path(edges, float(cost[order[0]] - offset), frac_s[edges[0]], frac_t[edges[-1]])
                times, turns = router.path_times(path)
                lengths = g.length_m[path.edges] * traversed_fractions(len(path.edges), path.start_frac,
                                                                         path.end_frac)
                out[i] = (float(lengths.sum()), float((times + turns).sum()))
            except Exception:  # whatever went wrong, route_summary will report it properly
                out[i] = None
    except Exception:
        return [None] * len(destinations)
    return out


def _chain(pred: np.ndarray, source: int, node: int) -> np.ndarray:
    """Nodes on the predecessor chain from `node` back to (excluding) `source`."""
    nodes = []
    while node != source and node >= 0:
        nodes.append(node)
        node = int(pred[node])
    return np.array(nodes, dtype=np.int64)


def _has_tie(A_in: csr_matrix, dist: np.ndarray, pred: np.ndarray, chain: np.ndarray) -> bool:
    """True if some node on `chain` is reachable at (nearly) its best cost through a predecessor
    other than the one the search recorded, i.e. the path is not provably unique."""
    if not len(chain):
        return True
    starts, ends = A_in.indptr[chain], A_in.indptr[chain + 1]
    counts = ends - starts
    total = int(counts.sum())
    if not total:
        return False
    # position of every in-arc of every chain node inside A_in.indices / A_in.data
    first = np.repeat(starts - (np.cumsum(counts) - counts), counts)
    at = first + np.arange(total)
    owner = np.repeat(chain, counts)
    via = A_in.indices[at]
    reach = dist[via] + A_in.data[at]
    close = np.isfinite(reach) & (np.abs(reach - dist[owner]) <= TIE_TOLERANCE) & (via != pred[owner])
    return bool(close.any())
