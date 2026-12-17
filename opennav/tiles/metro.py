"""Traffic columns computed per metro instead of on the whole build graph (design R4, parity test P8).

`CostModel.urban()` normalises road density by the densest cell of the *loaded* graph and puts the
traffic "core" at that cell, using the graph's median latitude for its grid. Building one package from
two metros therefore changes every edge of both: the second metro's density and nodes move the
normaliser, the grid and the core. `metro_traffic_columns` runs the very same code on each metro's own
nodes and edges, so a metro's stored `urban`, `inbound` and `dist_core_km` columns are bit-for-bit those
of a build of that metro alone, as long as its edges keep their relative order in the build graph.

Metros are given explicitly as `(name, (west, south, east, north))`; how to derive them nationally (CBSA
polygons or similar) is open (R4). A node belongs to the first metro whose box holds it, an edge to the
metro of its tail. Nodes and edges outside every box form one more cluster, "rest", computed the same
way; a cluster with no major road gets `urban = 0` (no congestion) and reports it.
"""
from __future__ import annotations

from types import SimpleNamespace

import numpy as np

from ..engine.graph import RoadGraph, bearing, haversine
from ..engine.profile import CostModel, Params


def _assign(g: RoadGraph, metros) -> np.ndarray:
    """Cluster id per node: index into `metros`, or len(metros) for "rest"."""
    owner = np.full(g.n_nodes, len(metros), dtype=np.int64)
    for i, (_name, (west, south, east, north)) in reversed(list(enumerate(metros))):
        inside = (g.node_lon >= west) & (g.node_lon <= east) & (g.node_lat >= south) & (g.node_lat <= north)
        owner[inside] = i
    return owner


def metro_traffic_columns(g: RoadGraph, params: Params, metros) -> tuple[np.ndarray, np.ndarray, np.ndarray, dict]:
    """(urban, inbound, dist_core_km, report) for every edge of `g`; see the module docstring."""
    metros = [(str(name), tuple(float(v) for v in box)) for name, box in metros]
    names = [name for name, _ in metros] + ["rest"]
    if len(set(names)) != len(names):
        raise ValueError("metro names must be unique and must not be 'rest'")
    node_owner = _assign(g, metros)
    edge_owner = node_owner[g.src]
    mid = g.geom[(g.geom_off[:-1] + g.geom_off[1:]) // 2]
    heading = bearing(g.geom[g.geom_off[:-1], 0], g.geom[g.geom_off[:-1], 1],
                      g.geom[g.geom_off[1:] - 1, 0], g.geom[g.geom_off[1:] - 1, 1])
    urban = np.zeros(g.n_edges)
    inbound = np.zeros(g.n_edges)
    dist_core = np.zeros(g.n_edges)
    report = {}
    for cid, name in enumerate(names):
        eids = np.nonzero(edge_owner == cid)[0]  # ascending: the build graph's own edge order
        nodes = node_owner == cid
        if not len(eids):
            if nodes.any() or cid < len(metros):
                report[name] = dict(edges=0, nodes=int(nodes.sum()), core=None)
            continue
        # `CostModel.urban` reads only these fields; a geometry of one point per edge (its midpoint) gives
        # exactly the midpoints it computes from the full geometry.
        shell = SimpleNamespace(
            g=SimpleNamespace(geom=mid[eids], geom_off=np.arange(len(eids) + 1), node_lat=g.node_lat[nodes],
                              cls=g.cls[eids], length_m=g.length_m[eids]),
            p=params, _urban=None, _core=None)
        try:
            values = CostModel.urban(shell)
            clat, clon = shell._core
        except ValueError:  # no major road at all: max() of nothing
            report[name] = dict(edges=int(len(eids)), nodes=int(nodes.sum()), core=None, no_major_roads=True)
            continue
        urban[eids] = values
        inbound[eids] = np.cos(np.radians(heading[eids] - bearing(mid[eids, 0], mid[eids, 1], clat, clon)))
        dist_core[eids] = haversine(mid[eids, 0], mid[eids, 1], clat, clon) / 1000.0
        report[name] = dict(edges=int(len(eids)), nodes=int(nodes.sum()), core=[float(clat), float(clon)])
    return urban, inbound, dist_core, report


def concat_graphs(a: RoadGraph, b: RoadGraph) -> RoadGraph:
    """One build graph holding `a` then `b` (no shared nodes), e.g. two separately built metros.

    `a`'s nodes and edges keep their indices, so per-metro columns of `a` are reproduced exactly; `b`'s
    indices, names, refs, segment ids, bans and signs are shifted. Segment ids must not collide."""
    if set(a.seg_ids) & set(b.seg_ids):
        raise ValueError("segment ids collide between the two graphs")
    nn, ne, ns = a.n_nodes, a.n_edges, len(a.seg_ids)

    def shift(ix, by):
        ix = np.asarray(ix)
        return np.where(ix >= 0, ix + by, ix).astype(ix.dtype)

    cat = np.concatenate
    return RoadGraph(
        node_lat=cat([a.node_lat, b.node_lat]), node_lon=cat([a.node_lon, b.node_lon]),
        src=cat([a.src, (b.src + nn).astype(a.src.dtype)]), dst=cat([a.dst, (b.dst + nn).astype(a.dst.dtype)]),
        length_m=cat([a.length_m, b.length_m]), cls=cat([a.cls, b.cls]), flags=cat([a.flags, b.flags]),
        speed_limit_kph=cat([a.speed_limit_kph, b.speed_limit_kph]),
        name_idx=cat([a.name_idx, shift(b.name_idx, len(a.names)).astype(a.name_idx.dtype)]),
        ref_idx=cat([a.ref_idx, shift(b.ref_idx, len(a.refs)).astype(a.ref_idx.dtype)]),
        seg_idx=cat([a.seg_idx, (b.seg_idx + ns).astype(a.seg_idx.dtype)]),
        piece_idx=cat([a.piece_idx, b.piece_idx]), forward=cat([a.forward, b.forward]),
        geom_off=cat([a.geom_off, (b.geom_off[1:] + a.geom_off[-1]).astype(a.geom_off.dtype)]),
        geom=cat([a.geom, b.geom]), bearing_start=cat([a.bearing_start, b.bearing_start]),
        bearing_end=cat([a.bearing_end, b.bearing_end]),
        names=list(a.names) + list(b.names), refs=list(a.refs) + list(b.refs),
        seg_ids=list(a.seg_ids) + list(b.seg_ids),
        signs={**a.signs, **{(f + ne, t + ne): v for (f, t), v in b.signs.items()}},
        banned=set(a.banned) | {(f + ne, t + ne) for f, t in b.banned},
        meta={**a.meta, "concat": [a.meta.get("source"), b.meta.get("source")]},
    )
