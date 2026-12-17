"""Cut a monolithic `RoadGraph` into Morton-range tiles and write an offline, hash-chained package.

The monolithic engine is the oracle: arcs come from `Router._build_turns`, node context from
`CostModel._node_context`, the traffic columns from `CostModel.urban()/core`, all computed on the whole
graph, so a boundary node has identical context in both tiles (design 4.3). Nothing in `opennav.engine`
is modified.

Ownership (design 4.3): a node belongs to the tile whose Morton range holds it; a directed edge to the
tile of its tail; a turn arc `(e_in -> e_out)` to the tile of the node it happens at. If `e_in` is owned
by another tile, the arc's tile stores a *ghost* of `e_in` holding exactly the fields turn costing reads.
Each ban is thus applied by exactly one tile, so no ban is lost or doubled at a cut.

Determinism: tiles are laid out by key (edges by `edge_key`, nodes by `node_key`, ghosts by `edge_key`),
so the same data in any parquet row order gives byte-identical tiles (tested).
"""
from __future__ import annotations

import json
import os
import platform
from pathlib import Path

import numpy as np

from ..engine.graph import RoadGraph, build_graph
from ..engine.profile import CostModel, Params
from ..engine.search import Router
from ..engine.graph import bearing, haversine
from .format import SCHEMA_VERSION, encode_tile
from .keys import NONE32, edge_key as _edge_key, h64, morton, node_key_from_end, piece_key as _piece_key, \
    sha256_bytes
from .vehicle import VehicleMeta, scan_vehicle_rules

MANIFEST = "manifest.json"
TRAFFIC_GEO_FIELDS = ("urban_radius_m", "urban_gamma")  # Params fields baked into stored traffic columns

KNOWN_BEHAVIOURS = [
    "car access, speed and turn-ban semantics are those of engine.graph.build_graph at build time",
    "turn bans with when.vehicle apply to cars (inherited quirk, design R7)",
    "during-conditioned bans and multi-hop bans are dropped (inherited)",
    "u-turn dead-end rule uses the car out-degree (inherited)",
]
HGV_KNOWN_BEHAVIOURS = [
    "hgv access, speed and turn-ban semantics are those of engine.graph.build_graph(profile=hgv@1) at build "
    "time: vehicle predicates evaluated for its 4.0 m / 20 t truck, vehicle-conditioned bans kept only when "
    "they apply to it",
    "hgv@1 uses the car speeds and the car cost model (only the allowed edges, bans and node context differ)",
    "during-conditioned bans and multi-hop bans are dropped (inherited)",
    "u-turn dead-end rule uses the hgv out-degree",
]
HGV_LIMITATIONS = [
    "hgv@1 package: pieces hgv@1 denies and car@1 allows are stored as non-routable records (x-edges)",
]


def _profile_text(profile_key: str) -> tuple[list, list]:
    """(known_behaviours, limitations) of a package of this profile; car@1 keeps its original text."""
    if profile_key == "car@1":
        return KNOWN_BEHAVIOURS, LIMITATIONS
    return HGV_KNOWN_BEHAVIOURS, HGV_LIMITATIONS + LIMITATIONS[1:]


def profile_fields(profile_key: str) -> dict:
    """Manifest fields that bind a non-car package to its profile definition (car@1 manifests are unchanged:
    car@1 is pinned by G1). The router refuses a package whose stored hash differs from the code's."""
    if profile_key == "car@1":
        return {}
    from ..engine.access import get_profile
    return {"profile_content_hash": get_profile(profile_key).content_hash}


LIMITATIONS = [
    "car profile only: no truck router; car-denied/heavy-allowed pieces are stored as non-routable records",
    "edge/node keys hash (segment id, piece ordinal, direction), not connector ids (RoadGraph keeps none)",
    "no names, signs or guidance sidecar; geometry is float64 lat/lon (not compacted)",
    "traffic columns (urban, inbound, core distance) are computed on the whole build graph, one core",
    "no overlay/shortcuts: routing is a bounded-cache Dijkstra over the turn-expanded graph",
]


def plan_boundaries(code_sorted: np.ndarray, weight_sorted: np.ndarray, target: int) -> np.ndarray:
    """Morton start codes of tiles 1.. (tile 0 starts at 0). Cuts only between distinct codes, so a
    node on a cut belongs to exactly one tile; ~`target` owned edges per tile."""
    cuts = []
    acc = 0
    n = len(code_sorted)
    i = 0
    while i < n:
        j = i
        while j < n and code_sorted[j] == code_sorted[i]:
            acc += int(weight_sorted[j])
            j += 1
        if acc >= target and j < n:
            cuts.append(int(code_sorted[j]))
            acc = 0
        i = j
    return np.array(cuts, dtype=np.uint64)


def _stable_node_keys(g: RoadGraph) -> np.ndarray:
    """Per node: hash of the smallest incident piece end (order independent)."""
    n = g.n_nodes
    best: list = [None] * n
    seg_ids = g.seg_ids
    for e in range(g.n_edges):
        s, p, fwd = seg_ids[g.seg_idx[e]], int(g.piece_idx[e]), bool(g.forward[e])
        a_node, b_node = (int(g.src[e]), int(g.dst[e])) if fwd else (int(g.dst[e]), int(g.src[e]))
        for node, end in ((a_node, 0), (b_node, 1)):
            tok = (s, p, end)
            if best[node] is None or tok < best[node]:
                best[node] = tok
    keys = np.zeros(n, dtype=np.uint64)
    for i, tok in enumerate(best):
        keys[i] = node_key_from_end(*tok) if tok is not None else h64("iso", g.node_lat[i], g.node_lon[i])
    return keys


def _traffic_columns(g: RoadGraph, model: CostModel):
    """urban, inbound (cos of heading vs bearing to core), distance to core in km - the stored inputs of
    `CostModel.traffic_factor` (same formulas)."""
    urban = model.urban()
    clat, clon = model.core
    mid = g.geom[(g.geom_off[:-1] + g.geom_off[1:]) // 2]
    to_core = bearing(mid[:, 0], mid[:, 1], clat, clon)
    heading = bearing(g.geom[g.geom_off[:-1], 0], g.geom[g.geom_off[:-1], 1],
                      g.geom[g.geom_off[1:] - 1, 0], g.geom[g.geom_off[1:] - 1, 1])
    return urban, np.cos(np.radians(heading - to_core)), haversine(mid[:, 0], mid[:, 1], clat, clon) / 1000.0


def _intern_rules(table: list, index: dict, recs: list[dict]) -> int:
    if not recs:
        return -1
    s = json.dumps(recs, sort_keys=True, separators=(",", ":"))
    if s not in index:
        index[s] = len(table)
        table.append(recs)
    return index[s]


def build_tiles(g: RoadGraph, out_dir: Path, *, params: Params | None = None, tile_target_edges: int = 15000,
                boundaries=None, data_version: str | None = None, vehicle: VehicleMeta | None = None,
                log=print) -> dict:
    """Write the package; returns the manifest dict. `boundaries` (Morton start codes of tiles 1..) overrides
    the automatic plan; the two-tile fixture passes `[2**63]` (the line lon = 0). The package's profile is
    the graph's (`g.meta["access_profile"]`, car@1 when absent): an hgv@1 graph gives an hgv@1 package with
    its own edges, turn arcs, bans and node context."""
    out_dir = Path(out_dir)
    profile_key = g.meta.get("access_profile", "car@1") if isinstance(g.meta, dict) else "car@1"
    behaviours, limitations = _profile_text(profile_key)
    params = params or Params.load()
    model = CostModel(g, params)
    n_e, n_n = g.n_edges, g.n_nodes

    # --- stable keys
    seg_ids = g.seg_ids
    ekey = np.array([_edge_key(seg_ids[g.seg_idx[e]], int(g.piece_idx[e]), bool(g.forward[e])) for e in range(n_e)],
                    dtype=np.uint64)
    pkey = np.array([_piece_key(seg_ids[g.seg_idx[e]], int(g.piece_idx[e])) for e in range(n_e)], dtype=np.uint64)
    nkey = _stable_node_keys(g)
    if len(np.unique(ekey)) != n_e:
        raise ValueError("edge_key collision or duplicate (segment, piece, direction)")
    if len(np.unique(nkey)) != n_n:
        raise ValueError("node_key collision")

    # --- arcs and partition
    r = Router.__new__(Router)
    r.g, r.model = g, model
    r._build_turns()
    t_in, t_out = r.t_in, r.t_out
    ncode = morton(g.node_lat, g.node_lon)
    out_deg = np.bincount(g.src, minlength=n_n)
    if boundaries is None:
        order = np.argsort(ncode, kind="stable")
        bnd = plan_boundaries(ncode[order], out_deg[order], tile_target_edges)
    else:
        bnd = np.array(sorted(int(b) for b in boundaries), dtype=np.uint64)
    n_t = len(bnd) + 1
    tile_of_node = np.searchsorted(bnd, ncode, side="right").astype(np.int64)
    tile_of_edge = tile_of_node[g.src]

    # --- local layout, by key
    node_ids = [np.nonzero(tile_of_node == t)[0] for t in range(n_t)]
    node_ids = [ids[np.argsort(nkey[ids], kind="stable")] for ids in node_ids]
    local_node = np.zeros(n_n, dtype=np.int64)
    for ids in node_ids:
        local_node[ids] = np.arange(len(ids))
    edge_ids = [np.nonzero(tile_of_edge == t)[0] for t in range(n_t)]
    edge_ids = [ids[np.argsort(ekey[ids], kind="stable")] for ids in edge_ids]
    local_edge = np.zeros(n_e, dtype=np.int64)
    for ids in edge_ids:
        local_edge[ids] = np.arange(len(ids))
    n_edges_t = [len(ids) for ids in edge_ids]

    # --- ghosts: edges owned elsewhere that enter a tile through an arc
    arc_tile = tile_of_node[g.dst[t_in]]
    cross = tile_of_edge[t_in] != arc_tile
    ghost_sets = [set() for _ in range(n_t)]
    for a_tile, e_in in zip(arc_tile[cross].tolist(), t_in[cross].tolist()):
        ghost_sets[a_tile].add(e_in)
    ghost_ids = [np.array(sorted(s, key=lambda e: ekey[e]), dtype=np.int64) for s in ghost_sets]
    ghost_ix = [{int(e): i for i, e in enumerate(ids)} for ids in ghost_ids]

    def in_slot(tile: int, e: int) -> int:
        return int(local_edge[e]) if tile_of_edge[e] == tile else n_edges_t[tile] + ghost_ix[tile][e]

    has_arcs = np.bincount(t_in, minlength=n_e) > 0
    dst_tile = tile_of_node[g.dst]
    dst_slot = np.full(n_e, NONE32, dtype=np.int64)
    for e in range(n_e):
        if has_arcs[e]:
            dst_slot[e] = in_slot(int(dst_tile[e]), e)

    # --- opposite direction
    by_piece = {(int(g.seg_idx[e]), int(g.piece_idx[e]), bool(g.forward[e])): e for e in range(n_e)}
    rev = np.full(n_e, -1, dtype=np.int64)
    for e in range(n_e):
        rev[e] = by_piece.get((int(g.seg_idx[e]), int(g.piece_idx[e]), not bool(g.forward[e])), -1)

    urban, inbound, dist_core = _traffic_columns(g, model)
    node_roads = model.node_roads.astype(np.uint8)
    node_arts = model.node_arterials.astype(np.uint8)
    lat0 = float(np.median(g.node_lat))

    vehicle = vehicle or VehicleMeta()
    # arcs per tile, in-slot sorted
    arc_slot = np.zeros(len(t_in), dtype=np.int64)
    for i in np.nonzero(cross)[0]:
        arc_slot[i] = in_slot(int(arc_tile[i]), int(t_in[i]))
    same = ~cross
    arc_slot[same] = local_edge[t_in[same]]
    arc_out_local = local_edge[t_out]

    data_version = data_version or f"opennav-tiles+s{SCHEMA_VERSION}"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "tiles").mkdir(exist_ok=True)
    x_by_tile: list[list[dict]] = [[] for _ in range(n_t)]
    for xe in vehicle.x_edges:
        x_by_tile[int(np.searchsorted(bnd, morton(xe["src"][0], xe["src"][1])[0], side="right"))].append(xe)

    tiles_meta = []
    for t in range(n_t):
        eids, nids, gids = edge_ids[t], node_ids[t], ghost_ids[t]
        E, N_, Gn = len(eids), len(nids), len(gids)
        geoms = [g.edge_geom(int(e)) for e in eids]
        goff = np.zeros(E + 1, dtype=np.int64)
        goff[1:] = np.cumsum([len(x) for x in geoms])
        geom = np.concatenate(geoms) if geoms else np.zeros((0, 2))
        rules_table, rules_index = [], {}
        vref = np.full(E, -1, dtype=np.int32)
        for i, e in enumerate(eids):
            recs = vehicle.edge_rules.get((seg_ids[g.seg_idx[e]], int(g.piece_idx[e]), bool(g.forward[e])))
            vref[i] = _intern_rules(rules_table, rules_index, recs)
        rev_t = np.where(rev[eids] >= 0, tile_of_edge[np.maximum(rev[eids], 0)], NONE32).astype(np.uint32) \
            if E else np.zeros(0, np.uint32)
        rev_l = np.where(rev[eids] >= 0, local_edge[np.maximum(rev[eids], 0)], NONE32).astype(np.uint32) \
            if E else np.zeros(0, np.uint32)
        rev_k = np.where(rev[eids] >= 0, ekey[np.maximum(rev[eids], 0)], 0).astype(np.uint64) \
            if E else np.zeros(0, np.uint64)
        # arcs
        mine = arc_tile == t
        a_slot, a_out = arc_slot[mine], arc_out_local[mine]
        o = np.lexsort((a_out, a_slot))
        a_slot, a_out = a_slot[o], a_out[o]
        arc_off = np.zeros(E + Gn + 1, dtype=np.int64)
        arc_off[1:] = np.cumsum(np.bincount(a_slot, minlength=E + Gn))
        # extent of everything the tile owns (edge geometry), for snapping
        extent = ([float(geom[:, 0].min()), float(geom[:, 0].max()), float(geom[:, 1].min()), float(geom[:, 1].max())]
                  if E else [])
        xs = x_by_tile[t]
        for xe in xs:
            xe["_ref"] = _intern_rules(rules_table, rules_index, xe["rules"])
        cols = {
            "node_key": nkey[nids], "node_lat": g.node_lat[nids], "node_lon": g.node_lon[nids],
            "node_roads": node_roads[nids], "node_arterials": node_arts[nids],
            "edge_key": ekey[eids], "piece_key": pkey[eids], "rev_key": rev_k, "rev_tile": rev_t, "rev_local": rev_l,
            "src_node": local_node[g.src[eids]].astype(np.uint32),
            "dst_tile": dst_tile[eids].astype(np.uint32), "dst_slot": dst_slot[eids].astype(np.uint32),
            "dst_node_key": nkey[g.dst[eids]],
            "length_m": g.length_m[eids], "cls": g.cls[eids].astype(np.int8), "flags": g.flags[eids].astype(np.int32),
            "speed_limit_kph": g.speed_limit_kph[eids],
            "bearing_start": g.bearing_start[eids], "bearing_end": g.bearing_end[eids],
            "urban": urban[eids], "inbound": inbound[eids], "dist_core_km": dist_core[eids],
            "geom_off": goff, "geom": geom, "vehicle_ref": vref,
            "ghost_key": ekey[gids], "ghost_cls": g.cls[gids].astype(np.int8),
            "ghost_flags": g.flags[gids].astype(np.int32), "ghost_length_m": g.length_m[gids],
            "ghost_bearing_end": g.bearing_end[gids], "ghost_dst_node": local_node[g.dst[gids]].astype(np.uint32),
            "arc_off": arc_off, "arc_out": a_out.astype(np.uint32), "arc_in": a_slot.astype(np.uint32),
            "x_edge_key": np.array([_edge_key(x["seg"], x["piece"], x["forward"]) for x in xs], dtype=np.uint64),
            "x_piece_key": np.array([_piece_key(x["seg"], x["piece"]) for x in xs], dtype=np.uint64),
            "x_length_m": np.array([x["length_m"] for x in xs], dtype=np.float64),
            "x_cls": np.array([x["cls"] for x in xs], dtype=np.int8),
            "x_src": np.array([x["src"] for x in xs], dtype=np.float64).reshape(-1, 2),
            "x_dst": np.array([x["dst"] for x in xs], dtype=np.float64).reshape(-1, 2),
            "x_vehicle_ref": np.array([x["_ref"] for x in xs], dtype=np.int32),
        }
        header = {"data_version": data_version, "tile_id": t,
                  "counts": {"nodes": N_, "edges": E, "ghosts": Gn, "arcs": int(len(a_out)), "x_edges": len(xs)},
                  "vehicle_rules": rules_table}
        blob = encode_tile(header, cols)
        name = f"tiles/{t:05d}.otile"
        tmp = out_dir / (name + ".tmp")
        tmp.write_bytes(blob)
        os.replace(tmp, out_dir / name)
        tiles_meta.append({"id": t, "file": name, "bytes": len(blob), "sha256": sha256_bytes(blob),
                           "nodes": N_, "edges": E, "ghosts": Gn, "arcs": int(len(a_out)), "x_edges": len(xs),
                           "extent": extent})

    body = {
        "format": "opennav-tiles", "schema_version": SCHEMA_VERSION, "data_version": data_version,
        "profile": profile_key, **profile_fields(profile_key),
        "boundaries": [f"{int(b):016x}" for b in bnd], "proj_lat0": lat0,
        "traffic_geo_params": {k: getattr(params, k) for k in TRAFFIC_GEO_FIELDS},
        "totals": {"nodes": n_n, "edges": n_e, "arcs": int(len(t_in)), "ghost_arcs": int(cross.sum()),
                   "bans": len(g.banned), "tiles": n_t,
                   "x_edges": len(vehicle.x_edges), "edges_with_vehicle_rules": len(vehicle.edge_rules),
                   "bans_with_vehicle_condition": vehicle.n_bans_with_vehicle},
        "vehicle_metadata": "present" if (vehicle.edge_rules or vehicle.x_edges or vehicle.n_bans_with_vehicle)
        else "absent-or-none-found",
        "known_behaviours": behaviours, "limitations": limitations,
        "build_host": {"python": platform.python_version(), "system": platform.system()},
        "tiles": tiles_meta,
    }
    body["manifest_hash"] = manifest_hash(body)
    tmp = out_dir / (MANIFEST + ".tmp")
    tmp.write_text(json.dumps(body, indent=1, sort_keys=True))
    os.replace(tmp, out_dir / MANIFEST)  # the manifest is written last
    log(f"tiles: {n_t} tiles, {n_e} edges, {int(cross.sum())} ghost arcs, "
        f"{sum(m['bytes'] for m in tiles_meta)} bytes")
    return body


def manifest_hash(body: dict) -> str:
    b = {k: v for k, v in body.items() if k != "manifest_hash"}
    return sha256_bytes(json.dumps(b, sort_keys=True, separators=(",", ":")).encode())


def build_tiles_from_parquet(segments_parquet: Path, out_dir: Path, *, log=print, profile=None, **kw) -> dict:
    """Overture segments parquet -> package of `profile` (an `engine.access.Profile` or its key; default
    car@1), with vehicle metadata preserved where the data has it."""
    from ..engine import access as A
    if isinstance(profile, str):
        profile = A.get_profile(profile)
    profile = profile or A.CAR1
    g = build_graph(Path(segments_parquet), log=log, profile=profile)
    return build_tiles(g, out_dir, vehicle=scan_vehicle_rules(Path(segments_parquet), profile), log=log, **kw)
