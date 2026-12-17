"""Vehicle-restriction metadata that the car graph throws away (docs/national-tiles.md section 3).

`engine.graph.build_graph` (the oracle) evaluates profile `car@1` (`engine.access`) and drops every
directed edge a car may not use; car@1 ignores every rule that has `when.vehicle`. This module re-reads the
same parquet with the same piece enumeration and keeps, profile-neutrally:

* `edge_rules`: for each *car* edge, the applicable rules that carry a `when.vehicle` predicate
  (normalised to SI where the unit is understood), in stored order;
* `x_edges`: pieces car@1 denies but `hgv@1` allows (`engine.access.HGV1`: hgv/truck modes, vehicle
  predicates evaluated for a 4.0 m / 20 t truck), as non-routable records (the design's "group B");
* `hgv_denied_car_edges`: car edges that hgv@1 may not use (for example a low bridge or a weight limit).

Limits (also in docs/tile-usage.md): the tile router is car only. A routable hgv graph is
`engine.union.build_union(...).view("hgv@1")` (monolithic, the P7 reference), not a tile package yet. Turn
bans with `when.vehicle` are only counted, because the car graph applies them to cars (car@1 quirk, R7)
and keeps no record of which condition produced a ban.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pyarrow.parquet as pq

from ..engine import access as A
from ..engine import graph as G
from ..engine.access import normalize_vehicle  # noqa: F401  (re-exported; it used to live here)

HEAVY_MODES = set(A.HGV1.modes)


def heavy_access(rules, frac: float, direction: str) -> bool:
    """May a heavy vehicle drive this piece/direction? Profile `hgv@1` of `engine.access`."""
    return A.evaluate_raw(A.HGV1, rules, frac, direction)[0]


@dataclass
class VehicleMeta:
    # (segment id, piece ordinal, forward) -> [rule record]
    edge_rules: dict = field(default_factory=dict)
    # non-routable car-denied / heavy-allowed directed pieces
    x_edges: list = field(default_factory=list)
    n_bans_with_vehicle: int = 0
    n_vehicle_rules_total: int = 0
    # car edges (seg id, piece, forward) that hgv@1 may not use
    hgv_denied_car_edges: set = field(default_factory=set)
    profiles: tuple = ("car@1", "hgv@1")


def _rule_record(r) -> dict:
    return A.compile_rule(r).record()


def scan_vehicle_rules(segments_parquet: Path) -> VehicleMeta:
    """Second pass over the segments parquet with `build_graph`'s piece enumeration."""
    cols = ["id", "class", "connectors", "access_restrictions", "prohibited_transitions", "geometry"]
    rows = pq.read_table(segments_parquet, columns=cols).to_pylist()
    meta = VehicleMeta()
    for r in rows:
        for pt in r["prohibited_transitions"] or []:
            if (pt.get("when") or {}).get("vehicle"):
                meta.n_bans_with_vehicle += 1
        c = r["class"]
        if c not in G.CLASS_CODE:
            continue
        conns = r["connectors"] or []
        if len(conns) < 2:
            continue
        try:
            coords = G._wkb_linestring(r["geometry"])
        except ValueError:
            continue
        if len(coords) < 2:
            continue
        seglen = G.haversine(coords[:-1, 1], coords[:-1, 0], coords[1:, 1], coords[1:, 0])
        cum = np.concatenate([[0.0], np.cumsum(seglen)])
        conns = sorted(conns, key=lambda x: x["at"])
        fracs = [float(x["at"]) for x in conns]
        pieces = G._split_line(coords, cum, fracs)
        rules = A.compile_rules(r["access_restrictions"])
        veh_rules = tuple(x for x in rules if x.vehicle is not None)
        for pi, piece in enumerate(pieces):
            if conns[pi]["connector_id"] == conns[pi + 1]["connector_id"]:
                continue
            plen = float(G.haversine(piece[:-1, 1], piece[:-1, 0], piece[1:, 1], piece[1:, 0]).sum())
            if plen <= 0.01:
                continue
            mid = 0.5 * (fracs[pi] + fracs[pi + 1])
            for direction, g_ in (("forward", piece), ("backward", piece[::-1])):
                fwd = direction == "forward"
                app = A.applicable(rules, mid, direction)
                ok, _flags = A.evaluate(A.CAR1, app)
                hgv_ok, _ = A.evaluate(A.HGV1, app)
                if ok:
                    recs = [x.record() for x in app if x.vehicle is not None]
                    if recs:
                        meta.edge_rules[(r["id"], pi, fwd)] = recs
                        meta.n_vehicle_rules_total += len(recs)
                    if not hgv_ok:
                        meta.hgv_denied_car_edges.add((r["id"], pi, fwd))
                elif hgv_ok:
                    meta.x_edges.append({
                        "seg": r["id"], "piece": pi, "forward": fwd, "length_m": plen,
                        "cls": G.CLASS_CODE[c],
                        "src": (float(g_[0, 1]), float(g_[0, 0])), "dst": (float(g_[-1, 1]), float(g_[-1, 0])),
                        "rules": [x.record() for x in veh_rules]})
    meta.x_edges.sort(key=lambda d: (d["seg"], d["piece"], d["forward"]))
    return meta
