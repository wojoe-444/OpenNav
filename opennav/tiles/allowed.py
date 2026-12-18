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

import os
from time import perf_counter

from .keys import NONE32, TileIntegrityError
from .store import TileCache, TileStore


class PathViolationError(TileIntegrityError):
    """A route the router was about to return uses an edge or a turn its profile does not allow (design 7.5:
    a build or runtime bug, never a route)."""


class PathChecker:
    def __init__(self, store: TileStore, cache_bytes: int = 300_000_000, ledger=None, line: str = "path_check"):
        self.cache = TileCache(store, cache_bytes, ledger=ledger, line=line)
        self.routes = self.edges = self.transitions = 0

    def release(self) -> None:
        """Drop every cached tile (nothing stays resident between checks)."""
        c = self.cache
        c._d.clear()
        c.resize()

    def violations(self, refs) -> list[str]:
        """Human-readable reasons, empty when every edge and turn is allowed. Each tile on the route is read
        at most twice (once for the edges it owns, once for the turns it owns), so a small cache suffices."""
        out: list[tuple[int, str]] = []
        self.routes += 1
        n = len(refs)
        self.edges += n
        self.transitions += max(n - 1, 0)
        head: list = [None] * n           # (head tile, in-slot) of each valid edge
        by_tile: dict[int, list[int]] = {}
        x_keys: dict[int, set] = {}  # per check, so memory does not grow with the tiles ever checked
        for i, ref in enumerate(refs):
            by_tile.setdefault(ref.tile, []).append(i)
        for t, idx in by_tile.items():
            with self.cache.acquire(t) as tile:
                keys, dst_t, dst_s = tile.c["edge_key"], tile.c["dst_tile"], tile.c["dst_slot"]
                for i in idx:
                    ref = refs[i]
                    if not 0 <= ref.local < tile.n_edges:
                        out.append((2 * i, f"edge {i}: local index {ref.local} outside tile {ref.tile}"))
                        continue
                    if int(keys[ref.local]) != int(ref.key):
                        out.append((2 * i, f"edge {i}: key {int(ref.key):#x} is not stored at tile "
                                           f"{ref.tile}/{ref.local}"))
                    if tile.id not in x_keys:
                        x_keys[tile.id] = set(tile.c["x_edge_key"].tolist())
                    if int(ref.key) in x_keys[tile.id]:
                        out.append((2 * i, f"edge {i}: key {int(ref.key):#x} is denied for the profile (x-edge)"))
                    head[i] = (int(dst_t[ref.local]), int(dst_s[ref.local]))
        turns: dict[int, list[int]] = {}
        for i in range(n - 1):
            if head[i] is None:
                continue
            head_tile, slot = head[i]
            if slot == NONE32 or refs[i + 1].tile != head_tile:
                out.append((2 * i + 1, f"turn {i}: no stored turn from {int(refs[i].key):#x} onto "
                                       f"{int(refs[i + 1].key):#x}"))
                continue
            turns.setdefault(head_tile, []).append(i)
        for t, idx in turns.items():
            with self.cache.acquire(t) as tile:
                for i in idx:
                    lo, hi = tile.arcs(head[i][1])
                    if refs[i + 1].local not in set(tile.c["arc_out"][lo:hi].tolist()):
                        out.append((2 * i + 1, f"turn {i}: {int(refs[i].key):#x} -> {int(refs[i + 1].key):#x} "
                                               "is not an allowed turn"))
        return [msg for _, msg in sorted(out, key=lambda x: x[0])]


class PathGuard:
    """The router's runtime allowed-edge check (design 7.5, gate G4): every route a tile router returns is
    counted, and checked with `PathChecker` against the package (never the sidecar that produced it) when the
    mode says so. A violation is counted and raised as `PathViolationError`, so the route is never returned.

    Modes (`TileRouter(path_check=...)`, default from the environment variable `OPENNAV_PATH_CHECK`):

    * `"all"`: check every route (tests, debugging, gate runs);
    * `"sample:N"` (default `sample:1000`): check the first route and then every N-th. The production
      counter: cost is about one tile read per tile on the route, every N routes;
    * `"off"`: count routes only.

    Checks read tiles through their own cache (`cache_bytes`, default 16 MB), not the router's. When sampling,
    the cache is emptied after each check, so between checks the guard holds no tiles (a check every N routes
    would rarely hit it anyway); only `"all"` keeps it warm from one route to the next."""

    DEFAULT = "sample:1000"

    def __init__(self, store: TileStore, mode: str | None = None, cache_bytes: int = 16_000_000, ledger=None):
        mode = mode or os.environ.get("OPENNAV_PATH_CHECK") or self.DEFAULT
        if mode == "all":
            every = 1
        elif mode == "off":
            every = 0
        elif mode.startswith("sample:") and mode[7:].isdigit() and int(mode[7:]) >= 1:
            every = int(mode[7:])
        else:
            raise ValueError(f"path_check must be 'all', 'off' or 'sample:N', not {mode!r}")
        self.mode, self.every = mode, every
        self._store, self._cache_bytes, self._ledger = store, cache_bytes, ledger
        self._checker = None
        self.routes = self.checked = self.violations = 0
        self.seconds = 0.0                  # wall time spent checking

    def __call__(self, route):
        n = self.routes
        self.routes += 1
        if self.every and n % self.every == 0:
            if self._checker is None:
                self._checker = PathChecker(self._store, self._cache_bytes, ledger=self._ledger)
            self.checked += 1
            t0 = perf_counter()
            try:
                bad = self._checker.violations(route.edges)
            finally:
                if self.every != 1:
                    self._checker.release()
            self.seconds += perf_counter() - t0
            if bad:
                self.violations += 1
                raise PathViolationError(f"route uses edges or turns not allowed for the profile: {bad[:3]}")
        return route

    def stats(self) -> dict:
        c = self._checker.cache.stats if self._checker is not None else {}
        return {"mode": self.mode, "routes": self.routes, "checked": self.checked, "violations": self.violations,
                "seconds": round(self.seconds, 6), "tile_reads": c.get("misses", 0), "bytes_read": c.get("bytes_read", 0),
                "peak_bytes": c.get("peak_bytes", 0)}
