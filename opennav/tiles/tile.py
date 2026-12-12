"""A tile in memory, and the per-parameter / per-time arrays derived from it.

Costs are not stored: they are recomputed from stored, parameter-independent inputs with the oracle's own
`CostModel` code (`features`, `feature_weights`, `turn_costs`) through a small shell object, so a tile
router cannot drift from the monolithic engine by re-implementation. The shell sees "in-space" arrays:
the tile's own edges followed by its ghosts, which is all turn costing reads about an incoming edge.
"""
from __future__ import annotations

import math
from datetime import datetime
from types import SimpleNamespace

import numpy as np

from ..engine.profile import CostModel, Params, _vec
from .keys import NONE32


class LoadedTile:
    def __init__(self, tile_id: int, header: dict, cols: dict, buf: bytes):
        self.id = tile_id
        self.header = header
        self.c = cols
        self._buf = buf  # keeps the numpy views alive
        cnt = header["counts"]
        self.n_nodes, self.n_edges, self.n_ghosts, self.n_arcs = cnt["nodes"], cnt["edges"], cnt["ghosts"], cnt["arcs"]
        self.vehicle_rules = header["vehicle_rules"]
        self._bbox = None
        self._shell = None
        self._derived = None  # (key, dict of arrays)
        self._extra = 0

    # ---- accounting
    @property
    def nbytes(self) -> int:
        n = len(self._buf) + self._extra
        if self._bbox is not None:
            n += self._bbox.nbytes
        return n

    # ---- geometry helpers
    def edge_geom(self, e: int) -> np.ndarray:
        off = self.c["geom_off"]
        return self.c["geom"][off[e]:off[e + 1]]

    def bbox(self) -> np.ndarray:
        """(E, 4) lat_min, lat_max, lon_min, lon_max of each owned edge's geometry."""
        if self._bbox is None:
            off, geom = self.c["geom_off"], self.c["geom"]
            if self.n_edges:
                st = off[:-1]
                self._bbox = np.c_[np.minimum.reduceat(geom[:, 0], st), np.maximum.reduceat(geom[:, 0], st),
                                   np.minimum.reduceat(geom[:, 1], st), np.maximum.reduceat(geom[:, 1], st)]
            else:
                self._bbox = np.zeros((0, 4))
        return self._bbox

    # ---- cost shell (oracle code on tile arrays)
    def _make_shell(self, params: Params) -> CostModel:
        c = self.c
        E = self.n_edges
        ghost_dst = c["ghost_dst_node"].astype(np.int64)
        # local edges whose head is in another tile never take part in a turn computed here
        dst = np.full(E + self.n_ghosts, -1, dtype=np.int64)
        local_head = np.full(E, -1, dtype=np.int64)
        arc_in, arc_out = c["arc_in"].astype(np.int64), c["arc_out"].astype(np.int64)
        # head node (local index) of every in-space edge that appears as an arc input
        # local edges: the head node is the tail of any arc's out edge
        if len(arc_in):
            heads = c["src_node"].astype(np.int64)[arc_out]
            dst[arc_in] = heads
        dst[E:] = ghost_dst
        nan = np.full(self.n_ghosts, np.nan)
        g = SimpleNamespace(
            n_edges=E, dst=dst,
            cls=np.concatenate([c["cls"], c["ghost_cls"]]),
            flags=np.concatenate([c["flags"], c["ghost_flags"]]),
            length_m=np.concatenate([c["length_m"], c["ghost_length_m"]]),
            bearing_start=np.concatenate([c["bearing_start"], nan]),
            bearing_end=np.concatenate([c["bearing_end"], c["ghost_bearing_end"]]),
            speed_limit_kph=c["speed_limit_kph"])
        shell = CostModel.__new__(CostModel)
        shell.g, shell.p = g, params
        shell.node_roads = c["node_roads"].astype(np.int64)
        shell.node_arterials = c["node_arterials"].astype(np.int64)
        self._extra += sum(a.nbytes for a in (dst, g.cls, g.flags, g.length_m, g.bearing_start, g.bearing_end))
        return shell

    def shell(self, params: Params) -> CostModel:
        if self._shell is None or self._shell.p is not params:
            self._shell = self._make_shell(params)
            self._derived = None
        return self._shell

    def _free_time(self, shell: CostModel, params: Params) -> np.ndarray:
        # features() reads only per-edge columns of the first E in-space entries
        g = shell.g
        E = self.n_edges
        sub = SimpleNamespace(n_edges=E, cls=g.cls[:E], flags=g.flags[:E], length_m=g.length_m[:E],
                              speed_limit_kph=g.speed_limit_kph)
        s2 = CostModel.__new__(CostModel)
        s2.g, s2.p = sub, params
        return s2.features() @ s2.feature_weights()

    def derive(self, params: Params, when: datetime | None, traffic: bool) -> dict:
        """free_time, edge_time and arc weights for (params, time key); cached on the tile (one key)."""
        if traffic:
            when = when or datetime.now()
            key = (when.weekday(), when.hour * 60 + when.minute, True)
        else:
            key = (None, None, False)
        shell = self.shell(params)
        if self._derived is not None and self._derived[0] == key:
            return self._derived[1]
        c = self.c
        free = self._free_time(shell, params)
        t = free.copy()
        if traffic:
            p = params
            h = when.hour + when.minute / 60.0
            am = p.am_amplitude * math.exp(-0.5 * ((h - p.am_peak_hour) / p.peak_width_h) ** 2)
            pm = p.pm_amplitude * math.exp(-0.5 * ((h - p.pm_peak_hour) / p.peak_width_h) ** 2)
            scale = p.weekend_scale if when.weekday() >= 5 else 1.0
            am, pm = scale * (am + p.offpeak_level), scale * pm
            inbound = c["inbound"]
            falloff = np.exp(-c["dist_core_km"] / p.core_falloff_km)
            radial = (am * inbound - pm * inbound)
            level = am + pm
            cw = _vec(p.class_weight)[c["cls"]]
            f = 1.0 + cw * c["urban"] * (level + p.dir_weight * radial * falloff)
            t = t * np.clip(f, 0.8, 4.0)
        arc_in, arc_out = c["arc_in"].astype(np.int64), c["arc_out"].astype(np.int64)
        turn = shell.turn_costs(arc_in, arc_out, routing=True) if len(arc_in) else np.zeros(0)
        arc_w = np.maximum(turn + t[arc_out], 1e-6)  # the oracle clamps every arc at 1e-6 (scipy treats 0 as "no arc")
        d = {"free": free, "edge_time": t, "arc_w": arc_w}
        self._derived = (key, d)
        self._extra += sum(a.nbytes for a in d.values())
        return d

    def turn_cost_real(self, in_slot: int, out_local: int, params: Params) -> float:
        """Seconds at the node between an incoming in-space edge and a local outgoing edge, no penalties."""
        shell = self.shell(params)
        return float(shell.turn_costs(np.array([in_slot]), np.array([out_local]), routing=False)[0])

    def arcs(self, slot: int) -> tuple[int, int]:
        off = self.c["arc_off"]
        return int(off[slot]), int(off[slot + 1])

    def x_edges(self) -> list[dict]:
        """Non-routable car-denied / heavy-allowed pieces with their preserved vehicle rules."""
        c, out = self.c, []
        for i in range(len(c["x_edge_key"])):
            ref = int(c["x_vehicle_ref"][i])
            out.append({"edge_key": int(c["x_edge_key"][i]), "piece_key": int(c["x_piece_key"][i]),
                        "length_m": float(c["x_length_m"][i]), "cls": int(c["x_cls"][i]),
                        "src": tuple(c["x_src"][i]), "dst": tuple(c["x_dst"][i]),
                        "rules": self.vehicle_rules[ref] if ref >= 0 else []})
        return out

    def vehicle_rules_of(self, local: int) -> list[dict]:
        ref = int(self.c["vehicle_ref"][local])
        return self.vehicle_rules[ref] if ref >= 0 else []
