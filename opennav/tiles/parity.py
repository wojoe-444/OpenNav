"""Build-parity checks of a package against the monolithic graph it was cut from (design P1-P3).

Everything is compared by *key*, never by index. Returns counts of differences; all zero means the tiles
reassemble to the oracle exactly (lengths, speeds, classes, flags, bearings, node context, arcs, and so
every turn ban, including those whose two segments sit in different tiles).
"""
from __future__ import annotations

import numpy as np

from ..engine.graph import RoadGraph
from ..engine.profile import CostModel, Params
from ..engine.search import Router
from .build import _stable_node_keys
from .keys import edge_key
from .store import TileStore


def check_build_parity(store: TileStore, g: RoadGraph, params: Params | None = None) -> dict:
    model = CostModel(g, params or Params.load())
    r = Router.__new__(Router)
    r.g, r.model = g, model
    r._build_turns()
    nkey = _stable_node_keys(g)
    ekey = [edge_key(g.seg_ids[g.seg_idx[e]], int(g.piece_idx[e]), bool(g.forward[e])) for e in range(g.n_edges)]
    want_arcs = {(ekey[a], ekey[b]) for a, b in zip(r.t_in.tolist(), r.t_out.tolist())}
    node_ctx = {int(nkey[i]): (int(model.node_roads[i]), int(model.node_arterials[i])) for i in range(g.n_nodes)}
    index = {ekey[e]: e for e in range(g.n_edges)}

    seen_edges, seen_nodes = {}, {}
    got_arcs = set()
    cross = 0
    diffs = {"length_m": 0, "cls": 0, "flags": 0, "speed_limit_kph": 0, "bearing_start": 0, "bearing_end": 0,
             "src_node_key": 0, "dst_node_key": 0, "node_context": 0, "geometry": 0,
             "ghost_fields": 0}
    dup_edges = dup_nodes = unknown_edges = ghost_unresolved = 0
    for t in range(store.n_tiles):
        tile = store.load(t)
        c = tile.c
        for i, k in enumerate(c["node_key"].tolist()):
            if k in seen_nodes:
                dup_nodes += 1
            seen_nodes[k] = t
            if node_ctx.get(k) != (int(c["node_roads"][i]), int(c["node_arterials"][i])):
                diffs["node_context"] += 1
        for i, k in enumerate(c["edge_key"].tolist()):
            if k in seen_edges:
                dup_edges += 1
            seen_edges[k] = t
            e = index.get(k)
            if e is None:
                unknown_edges += 1
                continue
            diffs["length_m"] += c["length_m"][i] != g.length_m[e]
            diffs["cls"] += c["cls"][i] != g.cls[e]
            diffs["flags"] += c["flags"][i] != g.flags[e]
            a, b = c["speed_limit_kph"][i], g.speed_limit_kph[e]
            diffs["speed_limit_kph"] += not (a == b or (np.isnan(a) and np.isnan(b)))
            diffs["bearing_start"] += c["bearing_start"][i] != g.bearing_start[e]
            diffs["bearing_end"] += c["bearing_end"][i] != g.bearing_end[e]
            diffs["src_node_key"] += int(c["node_key"][c["src_node"][i]]) != int(nkey[g.src[e]])
            diffs["dst_node_key"] += int(c["dst_node_key"][i]) != int(nkey[g.dst[e]])
            diffs["geometry"] += not np.array_equal(tile.edge_geom(i), g.edge_geom(e))
        in_keys = np.concatenate([c["edge_key"], c["ghost_key"]]).tolist()
        n_local = tile.n_edges
        arc_in, arc_out = c["arc_in"].tolist(), c["arc_out"].tolist()
        for a, o in zip(arc_in, arc_out):
            got_arcs.add((in_keys[a], int(c["edge_key"][o])))
            cross += a >= n_local
        for i, k in enumerate(c["ghost_key"].tolist()):
            e = index.get(k)
            if e is None:
                ghost_unresolved += 1
                continue
            diffs["ghost_fields"] += (c["ghost_cls"][i] != g.cls[e]) + (c["ghost_flags"][i] != g.flags[e]) \
                + (c["ghost_length_m"][i] != g.length_m[e]) + (c["ghost_bearing_end"][i] != g.bearing_end[e])
    return {
        "edges": len(seen_edges), "edges_expected": g.n_edges, "nodes": len(seen_nodes), "nodes_expected": g.n_nodes,
        "dup_edges": dup_edges, "dup_nodes": dup_nodes, "unknown_edges": unknown_edges,
        "arcs": len(got_arcs), "arcs_expected": len(want_arcs),
        "arcs_missing": len(want_arcs - got_arcs), "arcs_extra": len(got_arcs - want_arcs),
        "cross_tile_arcs": cross, "ghost_unresolved": ghost_unresolved,
        "field_diffs": {k: int(v) for k, v in diffs.items()},
    }


def parity_ok(rep: dict) -> bool:
    return (rep["edges"] == rep["edges_expected"] and rep["nodes"] == rep["nodes_expected"]
            and rep["arcs"] == rep["arcs_expected"] and not any(rep["field_diffs"].values())
            and not (rep["dup_edges"] or rep["dup_nodes"] or rep["unknown_edges"] or rep["arcs_missing"]
                     or rep["arcs_extra"] or rep["ghost_unresolved"]))
