"""Vehicle-restriction metadata that the car graph throws away (docs/national-tiles.md section 3).

`engine.graph.build_graph` (the oracle, unchanged) evaluates Overture access rules for a private car and
drops every directed edge a car may not use; it also ignores every rule that has `when.vehicle`
(weight / height / width / length / axle limits). This module re-reads the same parquet with the same
piece enumeration and keeps, profile-neutrally:

* `edge_rules`: for each *car* edge, the applicable rules that carry a `when.vehicle` predicate
  (normalised to SI where the unit is understood), in stored order;
* `x_edges`: pieces a car may NOT use but a heavy vehicle may (`heavy_access`), as non-routable records
  (the design's "group B"). They are stored in the tiles and readable, but no router uses them.

Limits (also in docs/tile-usage.md): `heavy_access` is a deliberately small prototype of the design's
`hgv@1` (mode set, rule order, no timed/conditional evaluation, vehicle predicates not evaluated);
there is no truck router; turn bans with `when.vehicle` are only counted, because the oracle's car graph
applies them to cars and keeps no record of which condition produced a ban.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pyarrow.parquet as pq

from ..engine import graph as G

HEAVY_MODES = {"motor_vehicle", "vehicle", "truck", "hgv"}

_LENGTH_M = {"m": 1.0, "cm": 0.01, "km": 1000.0, "ft": 0.3048, "in": 0.0254, "yd": 0.9144, "mi": 1609.344}
_WEIGHT_KG = {"kg": 1.0, "t": 1000.0, "lb": 0.45359237, "oz": 0.028349523125}
_DIM_UNITS = {"height": _LENGTH_M, "width": _LENGTH_M, "length": _LENGTH_M, "weight": _WEIGHT_KG}


def normalize_vehicle(preds) -> list[dict]:
    """Overture `when.vehicle` predicates -> [{dimension, comparison, value, unit, value_si}].

    `value_si` is metres or kilograms (axle_count: the count) and is None when the unit is not one we
    understand; the raw `value`/`unit` are always kept so nothing is lost."""
    out = []
    for p in preds or []:
        dim, val, unit = p.get("dimension"), p.get("value"), p.get("unit")
        si = None
        try:
            if dim == "axle_count":
                si = float(val)
            elif dim in _DIM_UNITS and unit in _DIM_UNITS[dim] and not isinstance(val, (list, tuple)):
                si = float(val) * _DIM_UNITS[dim][unit]
        except (TypeError, ValueError):
            si = None
        out.append({"dimension": dim, "comparison": p.get("comparison"),
                    "value": val if isinstance(val, (int, float, str, type(None))) else list(val),
                    "unit": unit, "value_si": si})
    return out


def heavy_access(rules, frac: float, direction: str) -> bool:
    """May a heavy vehicle drive this piece/direction? Same rule order and shape as `car_access`, with
    the heavy mode set. Vehicle predicates and `during` are not evaluated (they are preserved instead)."""
    allowed = True
    for r in rules or []:
        when = r.get("when") or {}
        if not G._applies(r.get("between"), frac) or not G._heading_ok(when, direction):
            continue
        modes = when.get("mode")
        if modes and not (set(modes) & HEAVY_MODES):
            continue
        if when.get("vehicle") or when.get("during"):
            continue
        conditional = bool(when.get("using") or when.get("recognized"))
        if r["access_type"] == "denied":
            if not conditional:
                allowed = False
        elif not conditional and modes:
            allowed = True
    return allowed


@dataclass
class VehicleMeta:
    # (segment id, piece ordinal, forward) -> [rule record]
    edge_rules: dict = field(default_factory=dict)
    # non-routable car-denied / heavy-allowed directed pieces
    x_edges: list = field(default_factory=list)
    n_bans_with_vehicle: int = 0
    n_vehicle_rules_total: int = 0


def _rule_record(r) -> dict:
    when = r.get("when") or {}
    rec = {"access_type": r.get("access_type"), "vehicle": normalize_vehicle(when.get("vehicle"))}
    for k in ("mode", "heading", "using", "recognized", "during"):
        if when.get(k):
            rec[k] = list(when[k]) if isinstance(when[k], (list, tuple)) else when[k]
    if r.get("between"):
        rec["between"] = [float(x) for x in r["between"]]
    return rec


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
        rules = r["access_restrictions"] or []
        for pi, piece in enumerate(pieces):
            if conns[pi]["connector_id"] == conns[pi + 1]["connector_id"]:
                continue
            plen = float(G.haversine(piece[:-1, 1], piece[:-1, 0], piece[1:, 1], piece[1:, 0]).sum())
            if plen <= 0.01:
                continue
            mid = 0.5 * (fracs[pi] + fracs[pi + 1])
            for direction, g_ in (("forward", piece), ("backward", piece[::-1])):
                fwd = direction == "forward"
                ok, _flags = G.car_access(rules, mid, direction)
                if ok:
                    recs = [_rule_record(x) for x in rules
                            if (x.get("when") or {}).get("vehicle")
                            and G._applies(x.get("between"), mid) and G._heading_ok(x.get("when"), direction)]
                    if recs:
                        meta.edge_rules[(r["id"], pi, fwd)] = recs
                        meta.n_vehicle_rules_total += len(recs)
                elif heavy_access(rules, mid, direction):
                    meta.x_edges.append({
                        "seg": r["id"], "piece": pi, "forward": fwd, "length_m": plen,
                        "cls": G.CLASS_CODE[c],
                        "src": (float(g_[0, 1]), float(g_[0, 0])), "dst": (float(g_[-1, 1]), float(g_[-1, 0])),
                        "rules": [_rule_record(x) for x in rules if (x.get("when") or {}).get("vehicle")]})
    meta.x_edges.sort(key=lambda d: (d["seg"], d["piece"], d["forward"]))
    return meta
