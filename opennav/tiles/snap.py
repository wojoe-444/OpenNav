"""Oracle-faithful snapping over a tile package, without the monolithic graph at query time.

`engine.search.Router.snap` is not "the nearest admissible edge". It is:

1. the 64 nearest *densified vertices* (every edge's polyline, plus a point every ~25 m on sparse edges) to
   the query, found with a KD-tree over the whole graph;
2. the owners of those 64 points, *admissible or not*, in global edge-index order (`np.unique`);
3. a hysteresis walk over that list: the first edge wins, and a later edge replaces it only if it is more than
   0.05 m closer;
4. the winner's `(segment, piece)`, with every candidate of the same piece (so one direction only if only one
   direction owns one of the 64 points).

`snap_oracle` reproduces each step from tile data: the vertices are rebuilt with the oracle's arithmetic from
the stored geometry and `length_m` (bit-identical), the 64 nearest are found by visiting tiles and edges
nearest-first with exact bounding-box lower bounds, and steps 2-4 run unchanged. One thing the package does
not carry is step 2's *order*: the global edge index is a build-time accident (segment row order in the source
parquet) that no stored column encodes. Without it, candidates fall back to `edge_key` order, which is exact
whenever the winner is unambiguous (`TileSnap.tie` is False) and a deterministic stand-in otherwise.

`write_snap_order` adds the missing order as an *optional sidecar* next to the package (`snap-order/`),
bound to the manifest hash and checked like a tile. It does not touch the manifest, the tiles or the schema;
a package without it works exactly as before. With it, `tie` only reports a genuine KD-tree boundary tie.

When prepared pages carry v2 spatial snap blocks (`snap_pages.NativeSnapPages`, `snap.bin` v2), `snap_oracle`
runs steps 1-4 in Rust (`native/src/snap.rs`) with the same arithmetic. The Python code below remains the
reference and the fallback for v1 blocks and raw tiles; `tests/test_snap_native.py` and docs/snap-v2.md hold the
parity checks.

Measured on local Atlanta (64 tiles, 1,010,903 edges; endpoints of the benchmarks/native_atlanta.py corpus,
seeds 52 and 7, 2,800 points): with the sidecar 0 differences in edges, their order, fractions or distance, and
the 2 points where the oracle itself raises (its 64 nearest vertices are all motorway) raise `SnapError` here
too. Without it, 24 of the first 800 points are flagged `tie` (16 of them differ from the oracle) and none is
wrong while unflagged; the earlier radius rule differed on those 16 and also snapped the 2 oracle failures.
Independent seed-52 trips 1 and 11 (points 3 and 22) were such ties: pieces 0.05 m apart, winner = whichever
the source parquet listed first.

Residuals:
* No sidecar: ties are resolved by `edge_key` and flagged (`TileSnap.tie`); the flag is exact for the order
  question (the walk can only end on a piece within 0.05 m of the nearest candidate).
* `r_max_m` caps candidates (the oracle has no radius); a point farther than that from every vertex raises.
* An exact float tie at the 64th vertex distance is broken by the KD-tree in a way numpy cannot reproduce. It
  is resolved by `edge_key` and flagged only if taking the other owner would change the winner or its edges.
  numpy and cKDTree may also differ by one ulp in a vertex distance, which matters only at such a tie.
* The sidecar must be rebuilt (`write_snap_order`) whenever the package is, and is bound to its manifest hash;
  a mismatched or corrupt one fails closed with `TileIntegrityError`. It is 4 bytes per edge (4 MB for Atlanta)
  and read per tile through a 4 MB LRU, separate from the tile cache.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from collections import OrderedDict
from pathlib import Path

import numpy as np

from ..engine.graph import F_LINK, TRUNK
from .fileio import read_file
from .keys import SnapError, TileIntegrityError, edge_key

SNAP_HYSTERESIS_M = 0.05
SNAP_K = 64
ORDER_DIR = "snap-order"
ORDER_INDEX = "snap-order.json"
ORDER_FORMAT = "opennav-snap-order"
_CHUNK = 32


# ----------------------------------------------------------------------------- the optional order sidecar
def write_order_tile(root, tile: int, ranks: np.ndarray) -> dict:
    """Write one tile's `snap-order/NNNNN.u32` (the monolithic edge index of each owned edge, tile-local order)
    and return its index entry. Shared by `write_snap_order` and the streaming builder (stream.py), so both
    write the same bytes."""
    blob = np.asarray(ranks).astype("<u4").tobytes() if len(ranks) else b""
    name = f"{ORDER_DIR}/{tile:05d}.u32"
    tmp = Path(root) / (name + ".tmp")
    tmp.write_bytes(blob)
    os.replace(tmp, Path(root) / name)
    return {"id": tile, "file": name, "bytes": len(blob), "sha256": hashlib.sha256(blob).hexdigest()}


def write_order_index(root, manifest_hash: str, data_version: str, edges: int, tiles: list) -> dict:
    """Write `snap-order.json` (last: a sidecar is read only through its index) and return it."""
    body = {"format": ORDER_FORMAT, "version": 1, "manifest_hash": manifest_hash, "data_version": data_version,
            "edges": int(edges), "tiles": tiles}
    tmp = Path(root) / (ORDER_INDEX + ".tmp")
    tmp.write_text(json.dumps(body, indent=1, sort_keys=True))
    os.replace(tmp, Path(root) / ORDER_INDEX)
    return body


def write_snap_order(graph, root) -> dict:
    """Write `<root>/snap-order/` for a package cut from `graph`: per tile, the monolithic edge index of each
    owned edge (uint32, little-endian, in tile-local order). Offline, needs the build graph; the package
    itself is not modified and still verifies identically. Packages from the streaming builder can get the
    same files without the graph: `build_tiles_streaming(..., snap_order=True)`."""
    from .store import TileStore  # local: store imports build

    root = Path(root)
    store = TileStore(root)
    seg_ids = graph.seg_ids
    keys = np.array([edge_key(seg_ids[graph.seg_idx[e]], int(graph.piece_idx[e]), bool(graph.forward[e]))
                     for e in range(graph.n_edges)], dtype=np.uint64)
    order = np.argsort(keys, kind="stable")
    sorted_keys = keys[order]
    (root / ORDER_DIR).mkdir(exist_ok=True)
    tiles = []
    for t in range(store.n_tiles):
        tile = store.load(t)
        have = tile.c["edge_key"]
        pos = np.searchsorted(sorted_keys, have)
        if len(have) and (pos.max() >= len(sorted_keys) or not np.array_equal(sorted_keys[pos], have)):
            raise TileIntegrityError(f"tile {t}: edge keys are not those of this graph")
        tiles.append(write_order_tile(root, t, order[pos] if len(have) else np.zeros(0, np.uint32)))
    return write_order_index(root, store.manifest["manifest_hash"], store.data_version, graph.n_edges, tiles)


class SnapOrder:
    """Reader for the sidecar: `rank(tile, locals)` -> monolithic edge indices, via a small byte-bounded LRU."""

    def __init__(self, store, max_bytes: int = 4_000_000):
        self.root = Path(store.root)
        index = self.root / ORDER_INDEX
        try:
            body = json.loads(index.read_text())
        except OSError as e:
            raise TileIntegrityError(f"{index}: cannot read the snap-order index: {e}") from None
        except ValueError as e:
            raise TileIntegrityError(f"{index}: not valid JSON: {e}") from None
        if body.get("format") != ORDER_FORMAT or body.get("version") != 1:
            raise TileIntegrityError(f"{index}: not a snap-order index this reader understands")
        if body.get("manifest_hash") != store.manifest["manifest_hash"] or body.get("data_version") != store.data_version:
            raise TileIntegrityError(f"{index}: written for a different package (manifest hash / data_version)")
        tiles = body["tiles"]
        if len(tiles) != store.n_tiles:
            raise TileIntegrityError(f"{index}: {len(tiles)} tiles listed, package has {store.n_tiles}")
        for t, m in enumerate(tiles):
            if m["id"] != t or m["bytes"] != 4 * store.tiles[t]["edges"]:
                raise TileIntegrityError(f"{index}: tile {t} entry does not match the package")
        self.tiles = tiles
        self.max_bytes = int(max_bytes)
        self._d: OrderedDict[int, np.ndarray] = OrderedDict()
        self.bytes = 0

    @staticmethod
    def exists(store) -> bool:
        return (Path(store.root) / ORDER_INDEX).is_file()

    def ranks(self, tile: int) -> np.ndarray:
        arr = self._d.get(tile)
        if arr is not None:
            self._d.move_to_end(tile)
            return arr
        m = self.tiles[tile]
        try:
            blob = read_file(self.root / m["file"])
        except OSError as error:
            raise TileIntegrityError(f"cannot read snap-order tile {tile}") from error
        if len(blob) != m["bytes"] or hashlib.sha256(blob).hexdigest() != m["sha256"]:
            raise TileIntegrityError(f"{m['file']}: does not match the snap-order index")
        arr = np.frombuffer(blob, dtype="<u4")
        if arr.nbytes > self.max_bytes:
            return arr
        self._d[tile] = arr
        self.bytes += arr.nbytes
        while self.bytes > self.max_bytes:
            _, old = self._d.popitem(last=False)
            self.bytes -= old.nbytes
        return arr


# ----------------------------------------------------------------------------- the oracle's vertex set
def densify(geo: np.ndarray, length_m: float) -> np.ndarray:
    """The oracle's `_build_snap_index` vertices of one edge, same arithmetic."""
    if length_m > 50 * (len(geo) - 1):  # sparse vertices: add points every ~25 m
        n = int(length_m // 25) + 2
        t = np.linspace(0, 1, n)
        d = np.r_[0, np.cumsum(np.hypot(*np.diff(geo, axis=0).T))]
        d = d / max(d[-1], 1e-12)
        geo = np.c_[np.interp(t, d, geo[:, 0]), np.interp(t, d, geo[:, 1])]
    return geo


def _hysteresis_walk(cands: list) -> tuple:
    win = None
    for x in cands:  # x = (d, ...) in the oracle's order
        if win is None or x[0] < win[0] - SNAP_HYSTERESIS_M:
            win = x
    return win


def box_distances(boxes, query, scale):
    s0, s1 = scale[0], scale[1]
    q0, q1 = query[0], query[1]
    g0 = np.maximum(np.maximum(boxes[:, 0] * s0 - q0, q0 - boxes[:, 1] * s0), 0.0)
    g1 = np.maximum(np.maximum(boxes[:, 2] * s1 - q1, q1 - boxes[:, 3] * s1), 0.0)
    return np.hypot(g0, g1)


def _raw_batches(router, order, tdist, q, k, r_max, kth):
    for t in order:
        if tdist[t] > min(r_max, kth()):
            break
        with router.cache.acquire(t) as tile:
            if not tile.n_edges:
                continue
            bd = box_distances(tile.bbox(), q, k)
            edges = np.nonzero(bd <= r_max)[0]
            edges = edges[np.argsort(bd[edges], kind="stable")]
            for i in range(0, len(edges), _CHUNK):
                chunk = edges[i:i + _CHUNK]
                if bd[chunk[0]] > kth():
                    break
                nd, nl = [], []
                for e in chunk.tolist():
                    v = densify(tile.edge_geom(e), float(tile.c["length_m"][e]))
                    dx, dy = v[:, 0] * k[0] - q[0], v[:, 1] * k[1] - q[1]
                    dd = np.sqrt(dx * dx + dy * dy)
                    nd.append(dd)
                    nl.append(np.full(len(dd), e, dtype=np.int64))
                yield t, np.concatenate(nd), np.concatenate(nl), tile.c


def snap_oracle(router, lat: float, lon: float, allow_highway: bool = False):
    """`Router.snap` over `router.store`; returns a `TileSnap` (see router.py for the dataclasses).

    With a v2 snap sidecar (`snap_pages.NativeSnapPages`) the whole function runs in Rust
    (`native/src/snap.rs`), bit-identical to the code below, which stays the reference (tiles and v1)."""
    if router.snap_pages is not None and router.snap_pages.native:
        return router.snap_pages.snap(router, lat, lon, allow_highway)
    from .router import EdgeRef, TileSnap, _project

    k = router.snap_k(lat, lon)
    r_max = router.r_max_m
    q = np.array([lat * k[0], lon * k[1]])
    tdist = box_distances(router.store.extents, q, k)
    # vectorised: a Python pass over every tile cost ~2 ms per snap at 1,667 tiles (and grows with the package)
    order = np.argsort(tdist, kind="stable")
    order = order[np.isfinite(tdist[order]) & (tdist[order] <= r_max)].tolist()

    pd = np.zeros(0)
    pt = np.zeros(0, dtype=np.int64)
    pl = np.zeros(0, dtype=np.int64)
    pk = np.zeros(0, dtype=np.uint64)
    retained = {}

    def kth() -> float:
        return float(np.partition(pd, SNAP_K - 1)[SNAP_K - 1]) if len(pd) >= SNAP_K else math.inf

    args = order, tdist, q, k, r_max, kth
    batches = router.snap_pages.batches(*args) if router.snap_pages is not None else _raw_batches(router, *args)
    for owner, distances, rows, columns in batches:
        local = columns['local'][rows] if router.snap_pages is not None else rows
        pd = np.concatenate((pd, distances))
        pt = np.concatenate((pt, np.full(len(rows), owner, dtype=np.int64)))
        pl = np.concatenate((pl, local))
        pk = np.concatenate((pk, columns['edge_key'][rows]))
        keep = pd <= kth()
        pd, pt, pl, pk = pd[keep], pt[keep], pl[keep], pk[keep]
        if router.snap_pages is not None:
            surviving = set(zip(pt.tolist(), pl.tolist()))
            retained = {key: value for key, value in retained.items() if key in surviving}
            offsets = columns['geom_off']
            for row in np.unique(rows[keep[-len(rows):]]):
                line = columns['geom'][offsets[row]:offsets[row + 1]].copy()
                retained[owner, int(columns['local'][row])] = (
                    int(columns['edge_key'][row]), columns['cls'][row], columns['flags'][row],
                    int(columns['piece_key'][row]), line)
        del columns
    if not len(pd):
        raise SnapError(f"no drivable road within {r_max:g} m of {lat},{lon}")

    # ---- the K nearest, with an explicit rule for an exact tie at the K-th distance
    extra: list = []  # owners of tied K-th points the KD-tree might have taken instead
    if len(pd) > SNAP_K:
        cut = kth()
        below = pd < cut
        at = np.nonzero(pd == cut)[0]
        need = SNAP_K - int(below.sum())
        if len(at) > need:
            at = at[np.argsort(pk[at], kind="stable")]
            chosen, dropped = at[:need], at[need:]
            owners_in = {(int(a), int(b)) for a, b in zip(pt[below], pl[below])} | \
                        {(int(pt[j]), int(pl[j])) for j in chosen}
            extra = sorted({(int(pt[j]), int(pl[j])) for j in dropped} - owners_in)
        else:
            chosen = at
        sel = np.r_[np.nonzero(below)[0], chosen]
        pt, pl = pt[sel], pl[sel]
    owners = sorted({(int(a), int(b)) for a, b in zip(pt, pl)})

    # ---- step 2: admissible owners, in the oracle's order where the package can say what that is
    rank = {}
    if router.snap_order is not None:
        for tl in {a for a, _ in owners + extra}:
            ranks = router.snap_order.ranks(tl)
            for a, b in owners + extra:
                if a == tl:
                    rank[(a, b)] = int(ranks[b])

    def details(tl, e):
        if router.snap_pages is not None:
            return retained[tl, e]
        with router.cache.acquire(tl) as tile:
            c = tile.c
            return int(c['edge_key'][e]), c['cls'][e], c['flags'][e], int(c['piece_key'][e]), tile.edge_geom(e)

    def candidate(tl, e):
        ek, cls, flags, piece, geometry = details(tl, e)
        if not allow_highway and not (cls > TRUNK and (flags & F_LINK) == 0):
            return None
        d, _frac, p = _project(geometry, q, k)
        if d > r_max:
            return None
        return (d, rank.get((tl, e), ek), ek, piece, tl, e, p)

    def resolve(members):
        cs = sorted((c for c in map(lambda m: candidate_of[m], members) if c is not None), key=lambda x: x[1])
        if not cs:
            return None
        win = _hysteresis_walk(cs)
        return win, [x for x in cs if x[3] == win[3]], cs

    candidate_of = {m: candidate(*m) for m in owners + extra}
    base = resolve(owners)
    if base is None:
        raise SnapError(f"no drivable road within {r_max:g} m of {lat},{lon}")
    win, same_piece, cands = base
    dist, _o, _ek, pkey, wt, wl, p = win
    # Ties. (a) Order: with no stored global order, the walk's winner can be any piece within 0.05 m of the
    # nearest candidate (and only those), so more than one such piece means `edge_key` order is a guess.
    # (b) Candidate set: an exact tie at the 64th vertex distance is broken by the KD-tree in a way numpy
    # cannot reproduce; it matters only if taking the other owners would change the winner or its edges.
    best = min(x[0] for x in cands)
    near_pieces = {x[3] for x in cands if x[0] <= best + SNAP_HYSTERESIS_M}
    tie = router.snap_order is None and len(near_pieces) > 1
    if extra and not tie:
        def shape(r):
            return None if r is None else (r[0][3], tuple(x[2] for x in r[1]))
        want = shape(base)
        variants = [owners + [m] for m in extra] + ([owners + extra] if len(extra) > 1 else [])
        tie = any(shape(resolve(v)) != want for v in variants)

    # ---- step 4: the winner's piece, only the directions that were candidates
    edges = []
    for d, o, ek, _pk, tl, e, _p in same_piece:
        _d, frac, _p2 = _project(details(tl, e)[-1], q, k, at=p)
        edges.append((EdgeRef(tl, e, ek), frac))
    return TileSnap(lat=float(p[0] / k[0]), lon=float(p[1] / k[1]), dist_m=float(dist), edges=edges, tie=tie,
                    piece_key=pkey)
