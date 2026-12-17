"""Vehicle-restriction metadata that the car graph throws away (docs/national-tiles.md section 3).

`engine.graph.build_graph` (the oracle) evaluates profile `car@1` (`engine.access`) and drops every
directed edge a car may not use; car@1 ignores every rule that has `when.vehicle`. This module re-reads the
same parquet with the same piece enumeration and keeps, profile-neutrally:

* `edge_rules`: for each *car* edge, the applicable rules that carry a `when.vehicle` predicate
  (normalised to SI where the unit is understood), in stored order;
* `x_edges`: pieces car@1 denies but `hgv@1` allows (`engine.access.HGV1`: hgv/truck modes, vehicle
  predicates evaluated for a 4.0 m / 20 t truck), as non-routable records (the design's "group B");
* `hgv_denied_car_edges`: car edges that hgv@1 may not use (for example a low bridge or a weight limit).

For a package of another profile (`scan_vehicle_rules(path, profile=A.HGV1)`, an hgv@1 tile package) the
same scan is made from that profile's side: `edge_rules` for the edges it allows, and `x_edges` for the pieces
it denies but car@1 allows. Turn bans with `when.vehicle` are only counted: car@1 applies them to cars
(R7 quirk), hgv@1 evaluates them for its truck at build time, and neither keeps the condition.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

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


def scan_vehicle_rules(segments_parquet: Path, profile: A.Profile = A.CAR1) -> VehicleMeta:
    """Second pass over the segments parquet with `build_graph`'s piece enumeration, for a package of
    `profile`. x-edges are pieces `profile` denies and the other built profile (hgv@1 for car@1, else car@1)
    allows; `hgv_denied_car_edges` is filled for car@1 only."""
    other = A.HGV1 if profile == A.CAR1 else A.CAR1
    cols = ["id", "class", "connectors", "access_restrictions", "prohibited_transitions", "geometry"]
    import pyarrow.parquet as pq  # build only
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
                ok, _flags = A.evaluate(profile, app)
                other_ok, _ = A.evaluate(other, app)
                if ok:
                    recs = [x.record() for x in app if x.vehicle is not None]
                    if recs:
                        meta.edge_rules[(r["id"], pi, fwd)] = recs
                        meta.n_vehicle_rules_total += len(recs)
                    if not other_ok and profile == A.CAR1:
                        meta.hgv_denied_car_edges.add((r["id"], pi, fwd))
                elif other_ok:
                    meta.x_edges.append({
                        "seg": r["id"], "piece": pi, "forward": fwd, "length_m": plen,
                        "cls": G.CLASS_CODE[c],
                        "src": (float(g_[0, 1]), float(g_[0, 0])), "dst": (float(g_[-1, 1]), float(g_[-1, 0])),
                        "rules": [x.record() for x in veh_rules]})
    meta.x_edges.sort(key=lambda d: (d["seg"], d["piece"], d["forward"]))
    return meta
