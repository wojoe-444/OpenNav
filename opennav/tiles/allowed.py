"""Is every edge of an unpacked route allowed for the package's profile? (design 7.5, gate G4)

A route is a list of `EdgeRef`s. It is allowed when each ref names a routable directed edge of its
tile (its stored `edge_key` matches, and it is not a profile-denied "x-edge"), and each consecutive
pair `(a, b)` is a turn arc stored by the tile that owns that turn: `b` sits in tile `a.dst_tile`, and
the arc list of `a`'s in-slot there (`a.dst_slot`: local index or ghost slot) contains `b`. Bans,
one-way directions and profile-denied pieces are absent from the package, so an arc or edge that is not
stored is exactly a move the profile forbids.

This reads only the package, never the sidecar that produced the route, so it checks shortcut
unpacking independently of the shortcut code. It is a verification tool, not a hot path: each
check touches every tile on the route through the given cache.
"""
from __future__ import annotations

from .keys import NONE32
from .store import TileCache, TileStore


class PathChecker:
    def __init__(self, store: TileStore, cache_bytes: int = 300_000_000):
        self.cache = TileCache(store, cache_bytes)
        self._x_keys: dict[int, set] = {}
        self.routes = self.edges = self.transitions = 0

    def _x(self, tile) -> set:
        if tile.id not in self._x_keys:
            self._x_keys[tile.id] = set(tile.c["x_edge_key"].tolist())
        return self._x_keys[tile.id]

    def violations(self, refs) -> list[str]:
        """Human-readable reasons, empty when every edge and turn is allowed."""
        out = []
        self.routes += 1
        for i, ref in enumerate(refs):
            self.edges += 1
            with self.cache.acquire(ref.tile) as tile:
                if not 0 <= ref.local < tile.n_edges:
                    out.append(f"edge {i}: local index {ref.local} outside tile {ref.tile}")
                    continue
                key = int(tile.c["edge_key"][ref.local])
                if key != int(ref.key):
                    out.append(f"edge {i}: key {int(ref.key):#x} is not stored at tile {ref.tile}/{ref.local}")
                if int(ref.key) in self._x(tile):
                    out.append(f"edge {i}: key {int(ref.key):#x} is denied for the profile (x-edge)")
                head_tile, slot = int(tile.c["dst_tile"][ref.local]), int(tile.c["dst_slot"][ref.local])
            if i + 1 == len(refs):
                break
            self.transitions += 1
            nxt = refs[i + 1]
            if slot == NONE32 or nxt.tile != head_tile:
                out.append(f"turn {i}: no stored turn from {int(ref.key):#x} onto {int(nxt.key):#x}")
                continue
            with self.cache.acquire(head_tile) as head:
                lo, hi = head.arcs(slot)
                if nxt.local not in set(head.c["arc_out"][lo:hi].tolist()):
                    out.append(f"turn {i}: {int(ref.key):#x} -> {int(nxt.key):#x} is not an allowed turn")
        return out
