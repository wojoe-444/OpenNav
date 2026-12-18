"""Single-best-route distance and ETA over a tile package, with a bounded tile cache.

Same semantics as `engine.search.Router.search` + `engine.summary.route_summary` (search state = directed
edge; arc weight = routing turn cost + time of the next edge; start-copy nodes for origin edges;
`offset - (1 - frac) * t` target arcs; every arc clamped at 1e-6; real seconds and metres computed from the
unpacked path with `traversed_fractions` and `routing=False` turns). The search is a heap Dijkstra that
loads tiles on demand: expanding an edge needs only the tile of the node it ends at, because that tile owns
the turn arcs there and the out-edges' costs. No tile is ever required to stay resident across steps.

Snapping (design 4.5), default `snap_mode="oracle"` (snap.py): the oracle's own algorithm - owners of the 64
nearest densified vertices, hysteresis walk in global edge order - rebuilt from tile geometry, tiles visited
nearest-extent first and each loaded transiently. The global edge order is read from the optional
`snap-order/` sidecar (`write_snap_order`); a package without it orders by `edge_key` and flags `TileSnap.tie`
wherever that could change the winner. `snap_mode="radius"` is the earlier behaviour: *all* admissible edges
within `r_max_m`, ties by `edge_key`. Both use `r_max_m` as a cap (the oracle has none). The projection
latitude is per area (design R5, `TileStore.proj_lat0_at`): inside a national@1 anchor metro its own `lat0`,
elsewhere the home tile's recorded `proj_lat0`, and in a package without either the manifest's `proj_lat0`
(the oracle's median node latitude: identical for the same graph).
"""
from __future__ import annotations

import heapq
import math
import operator
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime

import numpy as np

from ..engine.graph import F_LINK, TRUNK
from ..engine.profile import Params
from ..engine.search import traversed_fractions
from ..measure.ledger import active_ledger
from .keys import NONE32, NoRouteError, SearchLimitError, SnapError, TileMismatchError
from .allowed import PathGuard
from .snap import SnapOrder, snap_oracle
from .store import TileCache, TileStore

SNAP_HYSTERESIS_M = 0.05
PROFILE = "car@1"  # the default profile
# Profiles the tile routers serve. hgv@1 uses the car cost model on its own package (its own edges, turn arcs,
# bans and node context), as its monolithic oracle `Router(build_graph(profile=HGV1))` does.
PROFILES = ("car@1", "hgv@1")


def check_profile(store: TileStore, profile: str) -> None:
    """Fail closed unless the package was built for `profile`, with this code's definition of it."""
    have = store.manifest.get("profile")
    if profile not in PROFILES or have != profile:
        raise TileMismatchError(f"package profile {have!r}, requested {profile!r}; "
                                f"this router implements {list(PROFILES)}")
    if profile != "car@1":
        from ..engine.access import get_profile
        if store.manifest.get("profile_content_hash") != get_profile(profile).content_hash:
            raise TileMismatchError(f"package built with another definition of {profile!r} "
                                    "(profile_content_hash); rebuild it")


@dataclass(frozen=True)
class EdgeRef:
    tile: int
    local: int
    key: int


class EdgeList(Sequence):
    """A route's edges as three parallel arrays (tile, local id, edge key). It is a read-only sequence of
    `EdgeRef`, equal to the list of the same `EdgeRef`s; each `EdgeRef` is made only when it is read, so a batch
    that keeps only a route's distance and duration builds none (the native router's routes, review WP-A)."""

    __slots__ = ("tile", "local", "key")

    def __init__(self, tile, local, key):
        self.tile = np.asarray(tile, dtype=np.int64)
        self.local = np.asarray(local, dtype=np.int64)
        key = np.asarray(key)
        if key.dtype != np.uint64:  # edge keys are u64; any other integer type converts exactly or raises
            key = np.array([int(k) for k in key.tolist()], dtype=np.uint64)
        self.key = key
        if not (len(self.tile) == len(self.local) == len(self.key)):
            raise ValueError("EdgeList columns differ in length")

    def __len__(self) -> int:
        return len(self.key)

    def __getitem__(self, i):
        if isinstance(i, slice):
            return EdgeList(self.tile[i], self.local[i], self.key[i])
        i = operator.index(i)
        return EdgeRef(int(self.tile[i]), int(self.local[i]), int(self.key[i]))

    def __iter__(self):
        return map(EdgeRef, self.tile.tolist(), self.local.tolist(), self.key.tolist())

    def __reversed__(self):
        return map(EdgeRef, self.tile[::-1].tolist(), self.local[::-1].tolist(), self.key[::-1].tolist())

    def __eq__(self, other):
        if isinstance(other, EdgeList):
            return (len(self) == len(other) and bool(np.array_equal(self.tile, other.tile))
                    and bool(np.array_equal(self.local, other.local)) and bool(np.array_equal(self.key, other.key)))
        if isinstance(other, (list, tuple)):
            return list(self) == list(other)
        return NotImplemented

    __hash__ = None  # like a list

    def __repr__(self) -> str:
        return f"EdgeList({list(self)!r})"

    def __reduce__(self):
        return EdgeList, (self.tile, self.local, self.key)

    def keys(self) -> list[int]:
        """The edge keys in path order, as Python ints (no `EdgeRef`s made)."""
        return self.key.tolist()


@dataclass
class TileSnap:
    lat: float
    lon: float
    dist_m: float
    edges: list           # [(EdgeRef, fraction)]
    tie: bool = False     # another piece lies within the 0.05 m hysteresis of the winner
    piece_key: int = 0


@dataclass
class TileRoute:
    distance_m: float
    duration_s: float
    cost: float
    edges: list           # [EdgeRef]: a list, or an `EdgeList` (the native router), which compares equal to it
    start_frac: float
    end_frac: float
    tiles_touched: int = 0
    states: int = 0


class TileRouter:
    def __init__(self, store: TileStore, params: Params | None = None, *, cache_bytes: int = 150_000_000,
                 r_max_m: float = 2000.0, max_states: int = 5_000_000, snap_mode: str = "oracle",
                 snap_order: bool | None = None, profile: str = PROFILE, ledger=None, path_check: str | None = None):
        """`snap_order`: None = use the package's sidecar if present, True = require it, False = ignore it.
        `profile`: the routing profile the caller wants (`PROFILES`). A package (or a sidecar) built for
        another profile, or with another definition of it, is refused, never silently used (design 7.5).
        `ledger`: an `opennav.measure.Ledger` (default: the process's active one, normally none).
        `path_check`: the runtime allowed-edge check (`allowed.PathGuard`: "all", "sample:N" or "off"; default
        `OPENNAV_PATH_CHECK`, else "sample:1000"). Counters: `path_guard.stats()`."""
        if snap_mode not in ("oracle", "radius"):
            raise ValueError(f"snap_mode must be 'oracle' or 'radius', not {snap_mode!r}")
        check_profile(store, profile)
        self.profile = profile
        self.snap_mode = snap_mode
        self.store = store
        self.params = params or Params.load()
        store.check_params(self.params)
        self.ledger = ledger if ledger is not None else active_ledger()
        self.cache = TileCache(store, cache_bytes, ledger=self.ledger)
        self.r_max_m = r_max_m
        self.max_states = max_states
        self._k = proj_k(store.proj_lat0)  # the package default; a query snaps with `snap_k(lat, lon)` (R5)
        self._k_cache: dict = {}
        self.snap_order = None
        self.snap_pages = None  # spatial snap blocks (NativeTileRouter): v2 in Rust, or v1 in Python
        if snap_order or (snap_order is None and SnapOrder.exists(store)):
            self.snap_order = SnapOrder(store)
        self.path_guard = PathGuard(store, path_check, ledger=self.ledger)
        if self.ledger is not None:
            self._register_ledger()

    def _register_ledger(self) -> None:
        led, key, store = self.ledger, id(self), self.store
        # keyed by the store: thread routers (WP2.2) share one store, so it is counted once
        led.set("skeleton", ("store", id(store)), store.extents.nbytes + store.boundaries.nbytes
                + (store.root / "manifest.json").stat().st_size, basis="nbytes+model(manifest file size)")
        led.gauge("snap_index", (key, "order"), lambda: self.snap_order.bytes if self.snap_order else 0)
        led.gauge("snap_index", (key, "pages"), lambda: self.snap_pages.resident if self.snap_pages else 0)

    # ------------------------------------------------------------------ snapping
    def snap_k(self, lat: float, lon: float) -> tuple:
        """Projection constants for a query at (lat, lon): `TileStore.proj_lat0_at` (design R5)."""
        lat0 = self.store.proj_lat0_at(lat, lon)
        k = self._k_cache.get(lat0)
        if k is None:
            k = self._k_cache[lat0] = proj_k(lat0)
        return k

    def snap(self, lat: float, lon: float, allow_highway: bool = False) -> TileSnap:
        if self.snap_mode == "oracle":
            return snap_oracle(self, lat, lon, allow_highway)
        return self._snap_radius(lat, lon, allow_highway)

    def _snap_radius(self, lat: float, lon: float, allow_highway: bool = False) -> TileSnap:
        k = self.snap_k(lat, lon)
        q = np.array([lat * k[0], lon * k[1]])
        ext = self.store.extents
        # distance (metres, oracle projection) from q to each tile's extent
        lo = np.c_[ext[:, 0] * k[0], ext[:, 2] * k[1]]
        hi = np.c_[ext[:, 1] * k[0], ext[:, 3] * k[1]]
        gap = np.maximum(np.maximum(lo - q, q - hi), 0.0)
        tdist = np.hypot(gap[:, 0], gap[:, 1])
        order = np.argsort(tdist, kind="stable")
        order = order[np.isfinite(tdist[order]) & (tdist[order] <= self.r_max_m)].tolist()
        best_d = math.inf
        cands = []  # (distance, edge_key, piece_key, tile, local, p)
        for t in order:
            if tdist[t] > best_d + SNAP_HYSTERESIS_M:
                break
            with self.cache.acquire(t) as tile:
                if not tile.n_edges:
                    continue
                c = tile.c
                bb = tile.bbox()
                b0, b1 = bb[:, [0, 2]] * k, bb[:, [1, 3]] * k
                bg = np.maximum(np.maximum(b0 - q, q - b1), 0.0)
                bd = np.hypot(bg[:, 0], bg[:, 1])
                ok = (bd <= min(self.r_max_m, best_d + SNAP_HYSTERESIS_M))
                if not allow_highway:
                    ok &= (c["cls"] > TRUNK) & ((c["flags"] & F_LINK) == 0)
                for e in np.nonzero(ok)[0]:
                    d, _frac, p = _project(tile.edge_geom(int(e)), q, k)
                    if d <= self.r_max_m:
                        cands.append((d, int(c["edge_key"][e]), int(c["piece_key"][e]), t, int(e), p))
                        best_d = min(best_d, d)
        if not cands:
            raise SnapError(f"no drivable road within {self.r_max_m:g} m of {lat},{lon}")
        near = sorted((x for x in cands if x[0] <= best_d + SNAP_HYSTERESIS_M), key=lambda x: x[1])
        win = None
        for x in near:  # the oracle's hysteresis rule, in edge_key order
            if win is None or x[0] < win[0] - SNAP_HYSTERESIS_M:
                win = x
        dist, ekey_, pkey, wt, wl, p = win
        tie = len({x[2] for x in near}) > 1
        # both directions of the winning piece, each possibly owned by a different tile
        refs = [(wt, wl)]
        with self.cache.acquire(wt) as tile:
            rt, rl = int(tile.c["rev_tile"][wl]), int(tile.c["rev_local"][wl])
        if rt != NONE32:
            refs.append((rt, rl))
        edges = []
        for t, l in refs:
            with self.cache.acquire(t) as tile:
                _d, frac, _p = _project(tile.edge_geom(l), q, k, at=p)
                edges.append((EdgeRef(t, l, int(tile.c["edge_key"][l])), frac))
        edges.sort(key=lambda er: er[0].key)
        return TileSnap(lat=float(p[0] / k[0]), lon=float(p[1] / k[1]), dist_m=float(dist), edges=edges, tie=tie,
                        piece_key=pkey)

    # ------------------------------------------------------------------ search
    def route(self, origin: tuple[float, float], destination: tuple[float, float], departure: datetime | None,
              traffic: bool = True) -> TileRoute:
        src, dst = self.snap(*origin), self.snap(*destination)
        return self.search(src, dst, departure, traffic)

    def _edge_info(self, ref: EdgeRef, departure, traffic):
        with self.cache.acquire(ref.tile) as tile:
            d = tile.derive(self.params, departure, traffic)
            c = tile.c
            return (float(d["edge_time"][ref.local]), int(c["dst_tile"][ref.local]), int(c["dst_slot"][ref.local]))

    def search(self, src: TileSnap, dst: TileSnap, departure: datetime | None, traffic: bool = True) -> TileRoute:
        info = {}
        for ref, _f in src.edges + dst.edges:
            info[(ref.tile, ref.local)] = self._edge_info(ref, departure, traffic)
        frac_s = {(r.tile, r.local): f for r, f in src.edges}
        frac_t = {(r.tile, r.local): f for r, f in dst.edges}
        offset = float(max(info[s][0] for s in frac_t)) + 1.0
        tgt_w = {s: max(offset - (1 - frac_t[s]) * info[s][0], 1e-6) for s in frac_t}

        dist: dict = {}
        pred: dict = {}
        done = set()
        heap: list = []
        cnt = 0
        copies = list(frac_s)
        for i, s in enumerate(copies):
            w = max((1 - frac_s[s]) * info[s][0], 1e-6)
            dist[("S", i)] = w
            heapq.heappush(heap, (w, cnt, ("S", i), s, info[s][1], info[s][2]))
            cnt += 1
        best_T = math.inf
        touched = set()
        while heap:
            d, _c, st, edge, dt, ds = heapq.heappop(heap)
            if st in done:
                continue
            if d >= best_T:
                break
            done.add(st)
            if len(done) > self.max_states:
                raise SearchLimitError(f"query exceeded {self.max_states} states")
            if st[0] == "S":
                e_state = copies[st[1]]
                if e_state in frac_t and frac_t[e_state] >= frac_s[e_state]:
                    nd = d + max(offset - (1 - frac_t[e_state]) * info[e_state][0], 1e-6)
                    if nd < best_T:
                        best_T, pred["T"] = nd, st
            else:
                if edge in frac_t:
                    nd = d + tgt_w[edge]
                    if nd < best_T:
                        best_T, pred["T"] = nd, st
            if dt == NONE32 or ds == NONE32:
                continue
            with self.cache.acquire(dt) as tile:
                touched.add(dt)
                der = tile.derive(self.params, departure, traffic)
                lo, hi = tile.arcs(ds)
                outs, ws = tile.c["arc_out"][lo:hi], der["arc_w"][lo:hi]
                nxt_t = tile.c["dst_tile"]
                nxt_s = tile.c["dst_slot"]
                for o, w in zip(outs.tolist(), ws.tolist()):
                    ns = (dt, o)
                    nd = d + w
                    if nd < dist.get(ns, math.inf) and ns not in done:
                        dist[ns] = nd
                        pred[ns] = st
                        heapq.heappush(heap, (nd, cnt, ns, ns, int(nxt_t[o]), int(nxt_s[o])))
                        cnt += 1
        if not math.isfinite(best_T):
            raise NoRouteError("no route found between origin and destination")
        # unpack
        chain = []
        s = pred["T"]
        while True:
            chain.append(s)
            if s[0] == "S":
                break
            s = pred[s]
        chain.reverse()
        path = [copies[chain[0][1]]] + [s for s in chain[1:]]
        refs = []
        for (t, l) in path:
            with self.cache.acquire(t) as tile:
                refs.append(EdgeRef(t, l, int(tile.c["edge_key"][l])))
        sf, ef = frac_s[path[0]], frac_t[path[-1]]
        dist_m, dur_s = self.path_metrics(refs, sf, ef, departure, traffic)
        return self.path_guard(TileRoute(distance_m=dist_m, duration_s=dur_s, cost=best_T - offset, edges=refs,
                                         start_frac=sf, end_frac=ef, tiles_touched=len(touched), states=len(done)))

    def path_metrics(self, refs: list, start_frac: float, end_frac: float, departure, traffic) -> tuple[float, float]:
        """(metres, real seconds) of the driven part of a path: `Router.path_times` + length * fraction."""
        n = len(refs)
        times = np.zeros(n)
        lens = np.zeros(n)
        turns = np.zeros(n)
        frac = traversed_fractions(n, start_frac, end_frac)
        for i, r in enumerate(refs):
            with self.cache.acquire(r.tile) as tile:
                d = tile.derive(self.params, departure, traffic)
                times[i] = d["edge_time"][r.local] * frac[i]
                lens[i] = tile.c["length_m"][r.local] * frac[i]
                head_t, head_slot = int(tile.c["dst_tile"][r.local]), int(tile.c["dst_slot"][r.local])
            if i + 1 < n:
                nxt = refs[i + 1]
                with self.cache.acquire(head_t) as ht:
                    turns[i + 1] = ht.turn_cost_real(head_slot, nxt.local, self.params)
        return float(lens.sum()), float((times + turns).sum())


def proj_k(lat0: float) -> tuple:
    """`Router._k` for a projection latitude: same expression, so the same bits."""
    return (110540.0, 111320.0 * np.cos(np.radians(lat0)))


def _project(geo: np.ndarray, q: np.ndarray, k, at: np.ndarray | None = None):
    """Distance (m), fraction along the edge and projected point of q (or of `at`) on a (lat, lon) polyline.

    Identical arithmetic to `Router.snap`. With `at`, projects that point and returns its fraction."""
    if len(geo) == 2:
        k0, k1 = float(k[0]), float(k[1])
        ax, ay = float(geo[0, 0]) * k0, float(geo[0, 1]) * k1
        bx, by = float(geo[1, 0]) * k0, float(geo[1, 1]) * k1
        abx, aby = bx - ax, by - ay
        l2_raw = abx * abx + aby * aby
        l2 = l2_raw if l2_raw >= 1e-9 else 1e-9
        pt = q if at is None else at
        px, py = float(pt[0]), float(pt[1])
        t = ((px - ax) * abx + (py - ay) * aby) / l2
        if t < 0.0:
            t = 0.0
        elif t > 1.0:
            t = 1.0
        prx, pry = ax + abx * t, ay + aby * t
        dx, dy = prx - px, pry - py
        d = math.sqrt(dx * dx + dy * dy)
        seglen = math.sqrt(l2) if at is None else math.sqrt(l2_raw)
        frac = (t * seglen) / (seglen if seglen >= 1e-9 else 1e-9)
        return d, frac, np.array((prx, pry), dtype=np.float64)
    xy = geo * np.array(k, dtype=np.float64)
    a, b = xy[:-1], xy[1:]
    ab = b - a
    L2 = np.maximum((ab * ab).sum(1), 1e-9)
    pt = q if at is None else at
    t = np.clip(((pt - a) * ab).sum(1) / L2, 0.0, 1.0)
    proj = a + ab * t[:, None]
    diff = proj - pt
    d = np.sqrt((diff * diff).sum(1))
    i = int(np.argmin(d))
    seglens = np.sqrt(L2) if at is None else np.sqrt((ab * ab).sum(1))
    along = seglens[:i].sum() + t[i] * seglens[i]
    frac = float(along / max(seglens.sum(), 1e-9))
    return float(d[i]), frac, proj[i]
