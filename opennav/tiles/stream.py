"""Streaming, bounded-memory tile builder (docs/national-tiles.md work-plan step 3; usage: docs/tile-usage.md).

`build_tiles_from_parquet` (build.py) loads the whole `RoadGraph` and its turn arcs into memory. This builder
reads the same Overture segments parquet in row batches and never holds the graph: every stage works on a
bounded slice and spills to a work directory.

    1 map      (parallel, per row batch)  rows -> pieces/edges exactly as `engine.graph.build_graph` makes them,
                                          piece ends keyed by a 128-bit connector hash, turn bans, vehicle data
    2 nodes    (parallel, per hash bucket) connector -> node: first-seen coordinates, node key, out-degree
      plan     (main, chunked merge)      exact global median latitude(s); Morton boundaries (same greedy rule
                                          as `plan_boundaries`); tiles grouped to fit the memory budget
      route    (parallel, per bucket)     node -> tile; nodes and bans to tile groups; piece ends -> (tile, key)
    3 edges    (parallel, per row batch)  every directed edge to its owner tile group (+ a light copy to the
                                          head's tile group when that differs); urban density contributions
      urban    (parallel, per cell bucket) major-road length per 1.5 km cell, summed in a fixed order
    4 index    (parallel, per tile group) per tile: owned edge keys and ghost keys (for cross-tile slots)
    5 tiles    (parallel, per tile group) arcs, ghosts, node context, traffic columns, vehicle data -> .otile

Spills and open files (review WP4.1). The main process never holds more than one spill open at a time: the
duplicate-key check, the median and the Morton plan read each file's columns with `_read_col` (a ranged
`np.fromfile`) one file after another, so open descriptors do not grow with the number of row batches (the
Lower 48 has thousands; Linux's default `ulimit -n` is 1024). Stage 3 writes each batch's edges into one of
up to `parts` partitions by tile group (`edges/pNNN/bBBBBBB.sp`); stage 5 runs groups in order and deletes a
partition as soon as its last group is written, so the edge spills shrink while the tiles grow. The map spill
and the node-route spill are deleted once stage 3 has read them. Tile ids in spills are uint32.

Peak memory is set by `memory_mb` (batch rows, bucket counts and tile-group sizes are derived from it), not by
the input size. What still grows with the input is small and listed in docs/tile-usage.md (the urban cell
table grows with the area that has major roads; the manifest with the number of tiles).

Modes (docs/tile-usage.md, "Streaming builder"):

* `order="canonical"` (default) makes the two choices that could depend on row order by content: a
  connector's coordinates are those of its smallest `(segment id, piece, end)` piece end, and urban density is
  summed in `edge_key` order. Any row order gives byte-identical tiles, and on the same parquet the package is
  byte-identical to `build_tiles_from_parquet`, whose oracle (`engine.graph.build_graph`, graph build 2, and
  `CostModel.urban`) makes the same choices (G2).
* `order="file"` (legacy) reproduces graph build 1, the oracle before G2: the first piece end in file order, and
  sums in edge order. It is kept only to reproduce packages built before graph build 2.
* `traffic="global"` (default) is the oracle's single urban normaliser and core over the whole input.
  `traffic="anchored"` (national@1) replays the oracle per anchor metro (rows whose bbox meets the anchor
  bbox, i.e. the rows the region download keeps) and stores no traffic outside anchors; per-tile projection
  latitudes are recorded. See docs/tile-usage.md for the exact semantics and what is not done.
"""
from __future__ import annotations

import hashlib
import json
import math
import mmap
import os
import platform
import shutil
import struct
import time
from bisect import bisect_left, bisect_right
from collections import deque
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
from pathlib import Path

import numpy as np
import pyarrow.parquet as pq

from ..engine import access as A
from ..engine import graph as G
from ..engine.profile import Params
from .build import MANIFEST, TRAFFIC_GEO_FIELDS, _profile_text, manifest_hash, profile_fields
from .format import MAGIC, SCHEMA_VERSION, decode_tile, encode_tile
from .keys import NONE32, edge_key, h64, morton, node_key_from_end, piece_key, sha256_bytes
from .snap import ORDER_DIR, ORDER_INDEX, write_order_index, write_order_tile

BUILDER = "stream@1"
NATIONAL = "national@1"
COLUMNS = ["id", "names", "class", "subclass", "connectors", "road_flags", "access_restrictions", "speed_limits",
           "prohibited_transitions", "routes", "geometry"]
PIECE_BITS = 20                     # ord = row << 21 | piece << 1 | (end or direction)
ROW_SHIFT = PIECE_BITS + 1
MAJOR_MAX_CLS = G.TERTIARY          # profile.MAJOR == {motorway .. tertiary}
CELL_OFF = 1 << 23                  # packed urban cell key: domain << 48 | (gx + off) << 24 | (gy + off)
MAX_ANCHORS = 62                    # anchor-mask bits 1..62 of a uint64 (bit 0 = domain 0, everything)
U64 = np.uint64
TILE_DT = np.uint32                 # tile ids in spill files (read back as int64, so all arithmetic is unchanged)


# --------------------------------------------------------------------------------------------- small helpers
def _h128(s: str) -> tuple[int, int]:
    d = hashlib.blake2b(s.encode(), digest_size=16).digest()
    return int.from_bytes(d[:8], "little"), int.from_bytes(d[8:], "little")


def _write(path: Path, cols: dict, header: dict | None = None) -> int:
    blob = encode_tile(header or {}, cols)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(blob)
    os.replace(tmp, path)
    return len(blob)


class _Spill:
    """A spill file (same container as a tile) opened with mmap: slices are copied out, so only the pages a
    stage needs are read and nothing stays mapped after `close`."""

    def __init__(self, path: Path):
        self._f = open(path, "rb")
        self._mm = mmap.mmap(self._f.fileno(), 0, access=mmap.ACCESS_READ)
        self.header, self._cols = decode_tile(self._mm)

    def get(self, name: str, lo=None, hi=None) -> np.ndarray:
        return np.array(self._cols[name][lo:hi])

    def size(self, name: str) -> int:
        return len(self._cols[name])

    def close(self) -> None:
        self._cols = None
        self._mm.close()
        self._f.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _col_info(path: Path, names) -> dict[str, tuple[np.dtype, int, int]]:
    """(dtype, byte offset, length) of 1-D columns of a spill file, from its header alone. With `_read_col`,
    stages that merge one column over many spill files hold no file open between reads (O(1) descriptors:
    a national build has thousands of row batches, more than Linux's default `ulimit -n` of 1024)."""
    with open(path, "rb") as f:
        head = f.read(12)
        if head[:8] != MAGIC:
            raise RuntimeError(f"internal: {path} is not a spill file")
        (hlen,) = struct.unpack("<I", head[8:12])
        meta = json.loads(f.read(hlen))["columns"]
    out = {}
    for n in names:
        m = meta[n]
        if len(m["shape"]) != 1:
            raise RuntimeError(f"internal: spill column {n} is not 1-D")
        out[n] = (np.dtype(m["dtype"]), int(m["offset"]), int(m["shape"][0]))
    return out


def _read_col(path: Path, col: tuple[np.dtype, int, int], lo: int = 0, hi: int | None = None) -> np.ndarray:
    """Rows [lo, hi) of a column located by `_col_info`: one open, one read, closed again."""
    dt, off, n = col
    hi = n if hi is None else hi
    if hi <= lo:
        return np.zeros(0, dtype=dt)
    return np.fromfile(path, dtype=dt, count=hi - lo, offset=off + lo * dt.itemsize)


def _concat(parts: list[dict], names, empty: dict) -> dict:
    out = {}
    for n in names:
        arrs = [p[n] for p in parts if len(p[n])]
        out[n] = np.concatenate(arrs) if arrs else empty[n]
    return out


def _bucket_sort(key: np.ndarray, n_buckets: int):
    """Stable order grouping rows by bucket, and the bucket offsets (n_buckets + 1)."""
    order = np.argsort(key, kind="stable")
    off = np.searchsorted(key[order], np.arange(n_buckets + 1), side="left").astype(np.int64)
    return order, off


def _ragged_take(off: np.ndarray, data: np.ndarray, idx: np.ndarray):
    """Rows `idx` of a ragged array (offsets `off`), concatenated in that order -> (new_off, new_data)."""
    lens = (off[1:] - off[:-1])[idx]
    new_off = np.zeros(len(idx) + 1, dtype=np.int64)
    np.cumsum(lens, out=new_off[1:])
    if len(idx) == 0:
        return new_off, data[:0]
    starts = off[:-1][idx]
    gather = np.repeat(starts - new_off[:-1], lens) + np.arange(new_off[-1])
    return new_off, data[gather]


def _pack_strs(strs: list[str]) -> tuple[np.ndarray, np.ndarray]:
    """Strings as one uint8 blob + offsets, so a reader slices only the strings it needs (no header JSON)."""
    bs = [x.encode() for x in strs]
    off = np.zeros(len(bs) + 1, dtype=np.int64)
    np.cumsum([len(b) for b in bs], out=off[1:])
    return np.frombuffer(b"".join(bs), dtype=np.uint8).copy(), off


def _f2u(x: float) -> int:
    b = int(np.array([x], dtype=np.float64).view(np.uint64)[0])
    return (~b) & 0xFFFFFFFFFFFFFFFF if b >> 63 else b | (1 << 63)


def _u2f(u: int) -> float:
    b = u & ~(1 << 63) if u >> 63 else (~u) & 0xFFFFFFFFFFFFFFFF
    return float(np.array([b], dtype=np.uint64).view(np.float64)[0])


def _pack_cells(dom, gx, gy) -> np.ndarray:
    gx = np.asarray(gx, dtype=np.int64)
    gy = np.asarray(gy, dtype=np.int64)
    if len(gx) and (np.abs(gx).max() >= CELL_OFF or np.abs(gy).max() >= CELL_OFF):
        raise ValueError("urban grid cell index out of range (urban_radius_m too small?)")
    return (np.asarray(dom, dtype=np.int64) << 48) | ((gx + CELL_OFF) << 24) | (gy + CELL_OFF)


def _peak_mb() -> float | None:
    """This process's lifetime peak resident memory in MB (stats only; None if it cannot be read)."""
    try:
        import psutil
        mi = psutil.Process().memory_info()
        return round(getattr(mi, "peak_wset", 0) / 1e6, 1) or None
    except Exception:
        pass
    try:
        import resource
        return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1e3, 1)   # Linux: KiB
    except Exception:
        return None


def _main_mb() -> dict:
    """This process's current and lifetime-peak resident memory in MB (build statistics only)."""
    out = {"peak": _peak_mb()}
    try:
        import psutil
        out["now"] = round(psutil.Process().memory_info().rss / 1e6, 1)
    except Exception:
        pass
    return out


def _dir_bytes(p: Path) -> int:
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file())


class _Inline:
    """Executor stand-in for workers=1 (tests, debugging)."""

    def submit(self, fn, *a):
        class _F:
            def __init__(self, v):
                self.v = v

            def result(self):
                return self.v
        return _F(fn(*a))

    def map(self, fn, it):
        return [fn(x) for x in it]

    def shutdown(self, *a, **k):
        pass


# --------------------------------------------------------------------------------------------- options
class _Opts:
    def __init__(self, work: Path, order: str, traffic: str, anchors: list, H: int, params: Params,
                 profile: str = "car@1", snap_order: bool = False):
        self.work = str(work)
        self.snap_order = bool(snap_order)  # carry each edge's monolithic index (gix) to stage 5
        self.profile_key = profile          # the package's access profile; x-edges: denied by it, allowed by
        self.other_key = "hgv@1" if profile == "car@1" else "car@1"   # the other built profile
        self.order = order
        self.traffic = traffic
        self.anchors = [(str(n), tuple(float(x) for x in b)) for n, b in anchors]
        self.H = H
        self.urban_radius_m = float(params.urban_radius_m)
        self.urban_gamma = float(params.urban_gamma)

    @property
    def n_domains(self) -> int:       # domain 0 = everything; 1.. = anchors
        return 1 + len(self.anchors)

    def urban_domains(self) -> list[int]:
        return [0] if self.traffic == "global" else list(range(1, self.n_domains))


# --------------------------------------------------------------------------------------------- stage 1: map
_E_NAMES = ["eord", "ekey", "pkey", "rkey", "segh", "ident", "named", "cls", "flags", "length", "spd", "bs",
            "be", "am", "vr"]
_N_NAMES = ["ca", "cb", "oe", "lat", "lon", "car", "out", "seg", "am"]
_B_NAMES = ["ca", "cb", "from_s", "head", "to_s", "fin"]


def _anchor_mask(bb, geometry, anchors) -> int:
    m = 1
    if not anchors:
        return m
    if bb is None:
        try:
            xy = G._wkb_linestring(geometry)
            bb = {"xmin": xy[:, 0].min(), "xmax": xy[:, 0].max(), "ymin": xy[:, 1].min(), "ymax": xy[:, 1].max()}
        except Exception:
            return m
    for i, (_n, (w, s, e, n)) in enumerate(anchors):
        if bb["xmin"] <= e and bb["xmax"] >= w and bb["ymin"] <= n and bb["ymax"] >= s:
            m |= 1 << (i + 1)
    return m


def _anchor_masks(bboxes, anchors) -> list:
    """`_anchor_mask` of every row whose `bbox` is present, vectorised over rows and anchors (same float
    comparisons on the same Python floats); None where `bbox` is missing (the caller falls back to the row's
    geometry). Without anchors, every row's mask is 1."""
    n = len(bboxes)
    if not anchors:
        return [1] * n
    nan = float("nan")
    xy = np.array([(b["xmin"], b["xmax"], b["ymin"], b["ymax"]) if b is not None else (nan, nan, nan, nan)
                   for b in bboxes], dtype=np.float64).reshape(n, 4)
    a = np.array([b for _n, b in anchors], dtype=np.float64)          # (A, 4) west, south, east, north
    hit = ((xy[:, 0:1] <= a[None, :, 2]) & (xy[:, 1:2] >= a[None, :, 0])
           & (xy[:, 2:3] <= a[None, :, 3]) & (xy[:, 3:4] >= a[None, :, 1]))
    bits = np.left_shift(np.uint64(1), np.arange(1, len(anchors) + 1, dtype=np.uint64))
    m = (np.bitwise_or.reduce(np.where(hit, bits[None, :], np.uint64(0)), axis=1) | np.uint64(1)).tolist()
    return [m[i] if bboxes[i] is not None else None for i in range(n)]


def _hs(s: str) -> int:
    """`keys.h64` of an already-joined string (same bytes, same digest)."""
    v = int.from_bytes(hashlib.blake2b(s.encode(), digest_size=8).digest(), "little")
    return v or 1


def _split_line(coords: np.ndarray, cum: np.ndarray, fracs: list[float]) -> list[np.ndarray]:
    """`engine.graph._split_line` with Python floats and `bisect` instead of per-point numpy calls. Only
    + - * / and comparisons are involved (no transcendental functions, no fused multiply-add in either), so
    every coordinate is bit-identical; `tests/test_stream_build.py` checks it on random lines."""
    cl = cum.tolist()
    xs, ys = coords[:, 0].tolist(), coords[:, 1].tolist()
    total = cum[-1]
    last = len(cl) - 2

    def interp(d):
        i = bisect_right(cl, d) - 1
        i = 0 if i < 0 else (last if i > last else i)
        seg = cl[i + 1] - cl[i]
        t = 0.0 if seg <= 0 else (d - cl[i]) / seg
        return [xs[i] + t * (xs[i + 1] - xs[i]), ys[i] + t * (ys[i + 1] - ys[i])]

    pieces = []
    for a, b in zip(fracs[:-1], fracs[1:]):
        da, db = float(a * total), float(b * total)
        ia, ib = bisect_right(cl, da), bisect_left(cl, db)
        pts = [interp(da)] + [[xs[i], ys[i]] for i in range(ia, ib)] + [interp(db)]
        pieces.append(np.array(pts, dtype=np.float64))
    return pieces


def _pair_haversine(lines: list[np.ndarray]) -> np.ndarray:
    """`G.haversine` over consecutive points of the (n, 2) lon/lat arrays laid end to end: line k's step
    lengths are `out[s:s + len(line) - 1]` with s the sum of the earlier lines' lengths. Called on the same kind
    of strided column views as the oracle's per-line call, so every value is bit-identical to it."""
    if not lines:
        return np.zeros(0)
    xy = np.concatenate(lines)
    return G.haversine(xy[:-1, 1], xy[:-1, 0], xy[1:, 1], xy[1:, 0])


def _batch_columns(batch) -> dict:
    """Column-wise Python values: only `names.primary` and flat connector arrays are extracted, which is several
    times cheaper than `to_pylist()` of whole rows; every value is the same Python object type the oracle sees."""
    import pyarrow as pa
    import pyarrow.compute as pc
    n = batch.num_rows
    have = set(batch.schema.names)

    def col(c):
        if c not in have:
            return [None] * n
        a = batch.column(c)
        nulls = a.null_count
        if not pa.types.is_nested(a.type):
            return a.to_pylist()
        if nulls == n:
            return [None] * n
        if pa.types.is_struct(a.type) and not nulls and all(pa.types.is_floating(f.type) for f in a.type):
            # e.g. bbox: one flat list per field (struct_field applies the batch's offset), zipped into the same
            # dicts (field order, Python floats) to_pylist builds; a null field value falls back below
            names_ = [f.name for f in a.type]
            fields = [pc.struct_field(a, f) for f in names_]
            if not any(f.null_count for f in fields):
                return [dict(zip(names_, v)) for v in zip(*(f.to_pylist() for f in fields))]
            return a.to_pylist()
        if not nulls:
            return a.to_pylist()
        # mostly-null nested columns (access, speed limits, bans, routes, flags): to_pylist spends most of its
        # time on the null rows, so convert only the valid ones; the values are the same Python objects
        valid = np.flatnonzero(a.is_valid().to_numpy(zero_copy_only=False))
        out = [None] * n
        for i, v in zip(valid.tolist(), a.take(pa.array(valid)).to_pylist()):
            out[i] = v
        return out
    out = {c: col(c) for c in ("id", "class", "subclass", "road_flags", "access_restrictions", "speed_limits",
                               "prohibited_transitions", "routes", "geometry", "bbox")}
    if "names" in have:
        out["name"] = pc.struct_field(batch.column("names"), "primary").to_pylist()
    else:
        out["name"] = [None] * n
    ca = batch.column("connectors")
    lens = pc.list_value_length(ca).fill_null(0).to_numpy(zero_copy_only=False).astype(np.int64)
    flat = ca.flatten()
    fields = dict(zip([f.name for f in flat.type], flat.flatten()))
    out["conn_ids"] = fields["connector_id"].to_pylist()
    out["conn_at"] = fields["at"].to_pylist()
    out["conn_start"] = np.concatenate([[0], np.cumsum(lens)]).tolist()
    out["conn_null"] = ca.is_null().to_numpy(zero_copy_only=False).tolist()
    out["n"] = n
    return out


def _map_batch(job) -> dict:
    """Mirror of the per-row loop of `engine.graph.build_graph` and `vehicle.scan_vehicle_rules` (same helper
    functions, same arithmetic on the same per-row arrays), writing records instead of a graph."""
    bi, row_base, batch, o = job
    cb_ = _batch_columns(batch)
    del batch
    H = o.H
    prof, other = A.get_profile(o.profile_key), A.get_profile(o.other_key)
    E = {k: [] for k in _E_NAMES}
    geoms: list[np.ndarray] = []
    N = {k: [] for k in _N_NAMES}
    B = {k: [] for k in _B_NAMES}
    rules: list[str] = []
    rule_ix: dict[str, int] = {}
    x_edges: list[dict] = []
    n_bans_vehicle = 0
    n_rule_edges = 0
    conn_cache: dict[str, tuple[int, int]] = {}

    def ch(cid):
        v = conn_cache.get(cid)
        if v is None:
            v = conn_cache[cid] = _h128(cid)
        return v

    ids, at_all, cstart = cb_["conn_ids"], cb_["conn_at"], cb_["conn_start"]
    am_rows = _anchor_masks(cb_["bbox"], o.anchors)
    # rows that make pieces (the oracle's filters, in its order) and their coordinates
    rows_ok: list[tuple[int, np.ndarray]] = []
    for i in range(cb_["n"]):
        for pt in cb_["prohibited_transitions"][i] or []:
            if (pt.get("when") or {}).get("vehicle"):
                n_bans_vehicle += 1
        if cb_["class"][i] not in G.CLASS_CODE:
            continue
        lo, hi = cstart[i], cstart[i + 1]
        if cb_["conn_null"][i] or hi - lo < 2:
            continue
        try:
            coords = G._wkb_linestring(cb_["geometry"][i])
        except ValueError:
            continue
        if len(coords) < 2:
            continue
        if hi - lo > (1 << PIECE_BITS) - 1:
            raise ValueError(f"segment {cb_['id'][i]} has too many connectors")
        rows_ok.append((i, coords))
    # segment lengths of every row in one haversine call (elementwise, so each value is bit-identical to the
    # oracle's per-row call; pairs that straddle two rows are computed and never read), then each row's
    # cumulative length and pieces exactly as before
    seg_hv = _pair_haversine([c for _, c in rows_ok])
    split: list[tuple[list, list, list]] = []
    s0 = 0
    for i, coords in rows_ok:
        lo, hi = cstart[i], cstart[i + 1]
        cum = np.concatenate([[0.0], np.cumsum(seg_hv[s0:s0 + len(coords) - 1])])
        s0 += len(coords)
        cix = sorted(range(lo, hi), key=at_all.__getitem__)     # == sorted(conns, key=at): stable
        fracs = [float(at_all[j]) for j in cix]
        split.append(([ids[j] for j in cix], fracs, _split_line(coords, cum, fracs)))
    # piece lengths, likewise: one haversine call, then each piece's own .sum() (same values, same reduction)
    piece_hv = _pair_haversine([p for _, _, ps in split for p in ps])
    p0 = 0
    for (i, coords), (conn_ids, fracs, pieces) in zip(rows_ok, split):
        row = row_base + i
        bans_r = cb_["prohibited_transitions"][i]
        geometry = cb_["geometry"][i]
        sid = cb_["id"][i]
        am = am_rows[i]
        if am is None:
            am = _anchor_mask(None, geometry, o.anchors)
        segh = _hs("seg\x1f" + sid)
        sub = cb_["subclass"][i]
        base_flags = 0
        if sub == "link":
            base_flags |= G.F_LINK
        if sub in ("parking_aisle", "driveway", "drive_through"):
            base_flags |= G.F_PARKING
        plens = []
        for piece in pieces:
            plens.append(float(piece_hv[p0:p0 + len(piece) - 1].sum()))
            p0 += len(piece)
        c = cb_["class"][i]
        name = cb_["name"][i]
        rr = []
        for rt in cb_["routes"][i] or []:
            x = G._route_ref(rt.get("network"), rt.get("ref"))
            if x and x not in rr:
                rr.append(x)
        rr.sort(key=G._ref_rank)
        ref = "/".join(rr) or None
        ident = h64("N", name) if name is not None else (h64("R", ref) if ref is not None else h64("S", row))
        cls = G.CLASS_CODE[c]
        acc = cb_["access_restrictions"][i]
        speed = cb_["speed_limits"][i]
        road_flags = cb_["road_flags"][i]
        crules = A.compile_rules(acc)                           # engine.access, as build_graph and vehicle.py
        vrules = tuple(x for x in crules if x.vehicle is not None)
        ek_pre, pk_pre = f"e\x1f{sid}\x1f", f"p\x1f{sid}\x1f"
        sid_b = sid.encode()
        for pi, piece in enumerate(pieces):
            a, b = conn_ids[pi], conn_ids[pi + 1]
            if a == b:
                continue
            mid = 0.5 * (fracs[pi] + fracs[pi + 1])
            flags = base_flags
            for rf in road_flags or []:
                if G._applies(rf.get("between"), mid):
                    v = set(rf.get("values") or [])
                    if "is_tunnel" in v:
                        flags |= G.F_TUNNEL
                    if "is_bridge" in v:
                        flags |= G.F_BRIDGE
            plen = plens[pi]
            if plen <= 0.01:
                continue
            ok_dir = []
            for direction, (u_id, v_id), g in (("forward", (a, b), piece), ("backward", (b, a), piece[::-1])):
                fwd = direction == "forward"
                app = A.applicable(crules, mid, direction) if crules else ()
                ok, aflags = A.evaluate(prof, app)
                if not ok:
                    ok_dir.append(False)
                    if A.evaluate(other, app)[0]:
                        x_edges.append({
                            "seg": sid, "piece": pi, "forward": fwd, "length_m": plen, "cls": cls,
                            "src": (float(g[0, 1]), float(g[0, 0])), "dst": (float(g[-1, 1]), float(g[-1, 0])),
                            "rules": [x.record() for x in vrules]})
                    continue
                ok_dir.append(True)
                E["eord"].append((row << ROW_SHIFT) | (pi << 1) | (0 if fwd else 1))
                E["ekey"].append(_hs(f"{ek_pre}{pi}\x1f{1 if fwd else 0}"))
                E["pkey"].append(_hs(f"{pk_pre}{pi}"))
                E["segh"].append(segh)
                E["ident"].append(ident)
                E["named"].append(name is not None)
                E["cls"].append(cls)
                E["flags"].append(flags | aflags)
                E["length"].append(plen)
                E["spd"].append(G._speed_limit_kph(speed, mid, direction))
                E["am"].append(am)
                geoms.append(np.ascontiguousarray(g[:, ::-1]))
                recs = [x.record() for x in app if x.vehicle is not None]
                if recs:
                    n_rule_edges += 1
                    s = json.dumps(recs, sort_keys=True, separators=(",", ":"))
                    if s not in rule_ix:
                        rule_ix[s] = len(rules)
                        rules.append(s)
                    E["vr"].append(rule_ix[s])
                else:
                    E["vr"].append(-1)
            # reverse keys: both directions of a piece are made here, so the pairing is local
            if ok_dir[0] and ok_dir[1]:
                E["rkey"] += [E["ekey"][-1], E["ekey"][-2]]
            elif ok_dir[0] or ok_dir[1]:
                E["rkey"].append(0)
            car = ok_dir[0] or ok_dir[1]        # "car": some direction allowed for the package's profile
            for end, cid, pt_ in ((0, a, piece[0]), (1, b, piece[-1])):
                ca, cb = ch(cid)
                N["ca"].append(ca)
                N["cb"].append(cb)
                N["oe"].append((row << ROW_SHIFT) | (pi << 1) | end)
                N["lat"].append(pt_[1])
                N["lon"].append(pt_[0])
                N["car"].append(car)
                N["out"].append(int(ok_dir[0] if end == 0 else ok_dir[1]))
                N["seg"].append(sid_b)
                N["am"].append(am)
        for pt in bans_r or []:
            bn = A.compile_ban(pt)
            if not A.ban_applies(prof, bn):
                continue
            cid, to = bn.hops[0]
            if cid is None or to is None:
                continue
            ca, cb = ch(cid)
            hd, fh = bn.heading, bn.final_heading
            B["ca"].append(ca)
            B["cb"].append(cb)
            B["from_s"].append(segh)
            B["head"].append(0 if not hd else (1 if hd == "forward" else 2))
            B["to_s"].append(_hs("seg\x1f" + to))
            B["fin"].append(0 if not fh else (1 if fh == "forward" else 2))

    goff = np.zeros(len(geoms) + 1, dtype=np.int64)
    goff[1:] = np.cumsum([len(x) for x in geoms])
    cols = {
        "e_eord": np.array(E["eord"], dtype=U64), "e_ekey": np.array(E["ekey"], dtype=U64),
        "e_pkey": np.array(E["pkey"], dtype=U64), "e_rkey": np.array(E["rkey"], dtype=U64),
        "e_segh": np.array(E["segh"], dtype=U64), "e_ident": np.array(E["ident"], dtype=U64),
        "e_named": np.array(E["named"], dtype=np.uint8), "e_cls": np.array(E["cls"], dtype=np.int8),
        "e_flags": np.array(E["flags"], dtype=np.int32), "e_length": np.array(E["length"], dtype=np.float64),
        "e_spd": np.array(E["spd"], dtype=np.float64), "e_am": np.array(E["am"], dtype=np.uint64),
        "e_vr": np.array(E["vr"], dtype=np.int32), "e_goff": goff,
        "e_geom": np.concatenate(geoms) if geoms else np.zeros((0, 2)),
    }
    # bearings exactly as build_graph computes them (same expressions on the same kind of arrays)
    geom = cols["e_geom"]
    if len(geoms):
        starts, seconds = geom[goff[:-1]], geom[goff[:-1] + 1]
        lasts, pens = geom[goff[1:] - 1], geom[goff[1:] - 2]
        cols["e_bs"] = G.bearing(starts[:, 0], starts[:, 1], seconds[:, 0], seconds[:, 1])
        cols["e_be"] = G.bearing(pens[:, 0], pens[:, 1], lasts[:, 0], lasts[:, 1])
    else:
        cols["e_bs"] = np.zeros(0)
        cols["e_be"] = np.zeros(0)
    cols["e_ksorted"] = np.sort(cols["e_ekey"])
    # piece ends, grouped by connector bucket
    ca = np.array(N["ca"], dtype=U64)
    seg_w = max([len(s) for s in N["seg"]] + [1])
    n_cols = {"ca": ca, "cb": np.array(N["cb"], dtype=U64), "oe": np.array(N["oe"], dtype=U64),
              "lat": np.array(N["lat"], dtype=np.float64), "lon": np.array(N["lon"], dtype=np.float64),
              "car": np.array(N["car"], dtype=np.uint8), "out": np.array(N["out"], dtype=np.uint8),
              "seg": np.array(N["seg"], dtype=f"S{seg_w}"), "am": np.array(N["am"], dtype=np.uint64)}
    order, off = _bucket_sort((ca % U64(H)).astype(np.int64), H)
    for k, v in n_cols.items():
        cols["n_" + k] = v[order]
    cols["n_off"] = off
    bca = np.array(B["ca"], dtype=U64)
    b_cols = {"ca": bca, "cb": np.array(B["cb"], dtype=U64), "from_s": np.array(B["from_s"], dtype=U64),
              "head": np.array(B["head"], dtype=np.uint8), "to_s": np.array(B["to_s"], dtype=U64),
              "fin": np.array(B["fin"], dtype=np.uint8)}
    order, off = _bucket_sort((bca % U64(H)).astype(np.int64), H)
    for k, v in b_cols.items():
        cols["b_" + k] = v[order]
    cols["b_off"] = off
    cols["r_blob"], cols["r_off"] = _pack_strs(rules)
    cols["x_blob"], cols["x_off"] = _pack_strs([json.dumps(x) for x in x_edges])
    header = {"n_bans_vehicle": n_bans_vehicle, "n_rule_edges": n_rule_edges, "row_base": row_base,
              "rows": cb_["n"]}
    path = Path(o.work) / "map" / f"b{bi:06d}.sp"
    _write(path, cols, header)
    return {"peak_mb": _peak_mb(), "bi": bi, "rows": cb_["n"], "edges": len(E["eord"]), "ends": len(ca),
            "bans": len(bca),
            "n_bans_vehicle": n_bans_vehicle, "n_rule_edges": n_rule_edges, "x_edges": len(x_edges)}


# --------------------------------------------------------------------------------------------- stage 2: nodes
def _first_per_group(sort_cols: list[np.ndarray], ca: np.ndarray, cb: np.ndarray):
    """Order rows by (connector, *sort_cols) and return (order, group starts)."""
    order = np.lexsort(tuple(reversed(sort_cols)) + (cb, ca)) if len(ca) else np.zeros(0, dtype=np.int64)
    a, b = ca[order], cb[order]
    new = np.ones(len(order), dtype=bool)
    if len(order) > 1:
        new[1:] = (a[1:] != a[:-1]) | (b[1:] != b[:-1])
    return order, np.flatnonzero(new)


def _end_sort_cols(o: _Opts, oe: np.ndarray, seg: np.ndarray) -> list[np.ndarray]:
    if o.order == "file":
        return [oe]
    # canonical: (segment id, piece, end), independent of row order
    return [seg, (oe >> U64(1)) & U64((1 << PIECE_BITS) - 1), oe & U64(1)]


def _node_reduce(job) -> dict:
    h, n_batches, o = job
    work = Path(o.work)
    parts = []
    for bi in range(n_batches):
        with _Spill(work / "map" / f"b{bi:06d}.sp") as s:
            off = s.get("n_off")
            lo, hi = int(off[h]), int(off[h + 1])
            if hi > lo:
                parts.append({k: s.get("n_" + k, lo, hi) for k in _N_NAMES})
    empty = {"ca": np.zeros(0, U64), "cb": np.zeros(0, U64), "oe": np.zeros(0, U64), "lat": np.zeros(0),
             "lon": np.zeros(0), "car": np.zeros(0, np.uint8), "out": np.zeros(0, np.uint8),
             "seg": np.zeros(0, "S1"), "am": np.zeros(0, np.uint64)}
    d = _concat(parts, _N_NAMES, empty)
    del parts
    ca, cb, oe = d["ca"], d["cb"], d["oe"]
    order, starts = _first_per_group(_end_sort_cols(o, oe, d["seg"]), ca, cb)
    n = len(starts)
    first = order[starts]
    node_ca, node_cb = ca[first], cb[first]
    lat, lon = d["lat"][first], d["lon"][first]
    counts = np.diff(np.r_[starts, len(order)])
    node_of_sorted = np.repeat(np.arange(n), counts)
    node_of_end = np.empty(len(order), dtype=np.int64)
    node_of_end[order] = node_of_sorted
    outdeg = np.add.reduceat(d["out"][order].astype(np.int64), starts) if n else np.zeros(0, np.int64)
    # node key: smallest (segment id, piece, end) over the ends of car pieces (as _stable_node_keys), else iso
    nkey = np.zeros(n, dtype=U64)
    car = np.flatnonzero(d["car"])
    if len(car):
        pc = (oe[car] >> U64(1)) & U64((1 << PIECE_BITS) - 1)
        en = oe[car] & U64(1)
        o2, st2 = _first_per_group([d["seg"][car], pc, en], ca[car], cb[car])
        win = car[o2[st2]]
        for e_ix in win.tolist():
            nkey[node_of_end[e_ix]] = node_key_from_end(d["seg"][e_ix].decode(), int((oe[e_ix] >> U64(1)) &
                                                        U64((1 << PIECE_BITS) - 1)), int(oe[e_ix] & U64(1)))
    for i in np.flatnonzero(nkey == 0).tolist():
        nkey[i] = h64("iso", lat[i], lon[i])
    code = morton(lat, lon) if n else np.zeros(0, U64)
    cols = {"ca": node_ca, "cb": node_cb, "lat": lat, "lon": lon, "nkey": nkey, "code": code, "outdeg": outdeg,
            "end_oe": oe, "end_node": node_of_end, "nk_sorted": np.sort(nkey)}
    co = np.argsort(code, kind="stable")
    cols["pc"], cols["pw"] = code[co], outdeg[co]
    cols["lat_d0"] = np.sort(lat)
    if o.traffic == "anchored":
        for dom in range(1, o.n_domains):
            m = np.flatnonzero((d["am"] >> np.uint64(dom)) & np.uint64(1))
            o3, st3 = _first_per_group(_end_sort_cols(o, oe[m], d["seg"][m]), ca[m], cb[m])
            cols[f"lat_d{dom}"] = np.sort(d["lat"][m][o3[st3]])
    _write(work / "nodes" / f"h{h:04d}.sp", cols)
    return {"peak_mb": _peak_mb(), "h": h, "nodes": n, "ends": len(oe)}


def _u2f_vec(u: np.ndarray) -> np.ndarray:
    """`_u2f` of a uint64 array."""
    return np.where((u >> U64(63)) == 1, u & U64((1 << 63) - 1), ~u).view(np.float64)


_KTH_LEVELS = 16


def _kth(files: list[Path], name: str, k: int) -> float:
    """Exact k-th smallest (0-based) of the union of sorted float columns, by bisection on the order-preserving
    integer image of float64 (up to 64 rounds). A pass counts, in every file read one at a time, at all the
    points the next `_KTH_LEVELS` rounds can visit, then replays those rounds: the same rounds and result as
    one searchsorted per file per round, in 4 passes over the files and with no file held open."""
    cols = [_col_info(f, (name,))[name] for f in files]
    lo, hi = 0, (1 << 64) - 1
    while lo < hi:
        mids, frontier = [], [(lo, hi)]
        for _ in range(_KTH_LEVELS):
            nxt = []
            for a, b in frontier:
                if a < b:
                    m = (a + b) // 2
                    mids.append(m)
                    nxt.append((a, m))
                    nxt.append((m + 1, b))
            frontier = nxt
        x = _u2f_vec(np.array(mids, dtype=U64))
        nan = np.isnan(x)
        q = np.where(nan, 0.0, x)
        cnt = np.zeros(len(mids), dtype=np.int64)
        for f, c in zip(files, cols):
            if c[2]:
                cnt += np.searchsorted(_read_col(f, c), q, side="right")
        ok = dict(zip(mids, (nan | (cnt >= k + 1)).tolist()))      # a NaN probe moves hi down, as before
        for _ in range(_KTH_LEVELS):
            if lo >= hi:
                break
            mid = (lo + hi) // 2
            if ok[mid]:
                hi = mid
            else:
                lo = mid + 1
    return _u2f(lo)


def _median(files: list[Path], name: str) -> tuple[float | None, int]:
    n = sum(_col_info(f, (name,))[name][2] for f in files)
    if n == 0:
        return None, 0
    if n % 2:
        v = _kth(files, name, n // 2)
        return float(np.mean(np.array([v]))), n
    a, b = _kth(files, name, n // 2 - 1), _kth(files, name, n // 2)
    return float(np.mean(np.array([a, b]))), n            # exactly np.median's arithmetic


def _plan(files: list[Path], target: int, chunk: int) -> np.ndarray:
    """`build.plan_boundaries` over the union of the per-bucket code-sorted (code, out-degree) columns, merged in
    code-range chunks (same greedy rule, same result, bounded memory). Files are read one at a time: two passes
    over the small per-file code columns (sample, then chunk cuts), then one slice per file per chunk."""
    cols = [_col_info(f, ("pc", "pw")) for f in files]
    sizes = [c["pc"][2] for c in cols]
    total = sum(sizes)
    if total == 0:
        return np.zeros(0, dtype=U64)
    n_chunks = max(1, -(-total // chunk))
    sample = np.sort(np.concatenate([_read_col(f, c["pc"])[:: max(1, n * n_chunks // max(chunk, 1) + 1)]
                                     for f, c, n in zip(files, cols, sizes) if n]))
    splitters = np.unique(sample[np.linspace(0, len(sample) - 1, n_chunks + 1).astype(np.int64)[1:-1]])
    edges = [None] + [int(x) for x in splitters] + [None]
    # cut[i, j]: first row of file i in chunk j (== searchsorted(pc, edges[j], "left"); 0 and len at the ends)
    cut = np.zeros((len(files), len(edges)), dtype=np.int64)
    q = np.array(edges[1:-1], dtype=U64)
    for i, (f, c, n) in enumerate(zip(files, cols, sizes)):
        if n and len(q):
            cut[i, 1:-1] = np.searchsorted(_read_col(f, c["pc"]), q, side="left")
        cut[i, -1] = n
    cuts: list[int] = []
    acc = 0
    pending = False
    for j in range(len(edges) - 1):
        cs, ws = [], []
        for i, (f, c) in enumerate(zip(files, cols)):
            lo, hi = int(cut[i, j]), int(cut[i, j + 1])
            if hi > lo:
                cs.append(_read_col(f, c["pc"], lo, hi))
                ws.append(_read_col(f, c["pw"], lo, hi))
        if not cs:
            continue
        c = np.concatenate(cs)
        w = np.concatenate(ws)
        o = np.argsort(c, kind="stable")
        c, w = c[o], w[o]
        new = np.r_[True, c[1:] != c[:-1]]
        st = np.flatnonzero(new)
        uc, uw = c[st], np.add.reduceat(w, st)
        if pending:
            cuts.append(int(uc[0]))
            pending = False
        csum = np.cumsum(uw)
        p = 0
        while p < len(uc):
            base = int(csum[p - 1]) if p else 0
            i = int(np.searchsorted(csum, target - acc + base, side="left"))
            if i >= len(uc):
                acc += int(csum[-1]) - base
                break
            acc = 0
            if i + 1 < len(uc):
                cuts.append(int(uc[i + 1]))
            else:
                pending = True
            p = i + 1
    return np.array(cuts, dtype=U64)


def _node_route(job) -> dict:
    h, bnd, tile_group, batch_starts, n_batches, o = job
    work = Path(o.work)
    with _Spill(work / "nodes" / f"h{h:04d}.sp") as s:
        nd = {k: s.get(k) for k in ("ca", "cb", "lat", "lon", "nkey", "code", "end_oe", "end_node")}
    tile = np.searchsorted(bnd, nd["code"], side="right").astype(np.int64)
    grp = tile_group[tile] if len(tile) else np.zeros(0, np.int64)
    n_groups = int(tile_group.max()) + 1 if len(tile_group) else 1
    cols = {}
    order, off = _bucket_sort(grp, n_groups)
    cols.update({"nd_tile": tile[order].astype(TILE_DT), "nd_nkey": nd["nkey"][order], "nd_lat": nd["lat"][order],
                 "nd_lon": nd["lon"][order], "nd_off": off})
    # piece ends -> (tile, node key), grouped by row batch: read only by stage 3, so a separate file that is
    # deleted after it (the node and ban records above stay until the tiles are written)
    e_oe = nd["end_oe"]
    rows = (e_oe >> U64(ROW_SHIFT)).astype(np.int64)
    b_of = np.searchsorted(batch_starts, rows, side="right") - 1
    o2 = np.lexsort((e_oe, b_of))
    _write(work / "route" / f"h{h:04d}.sp",
           {"r_oe": e_oe[o2], "r_tile": tile[nd["end_node"][o2]].astype(TILE_DT),
            "r_nkey": nd["nkey"][nd["end_node"][o2]],
            "r_off": np.searchsorted(b_of[o2], np.arange(n_batches + 1), side="left").astype(np.int64)})
    # turn bans at this bucket's connectors -> tile group of the connector's node
    parts = []
    for bi in range(n_batches):
        with _Spill(work / "map" / f"b{bi:06d}.sp") as s:
            off_b = s.get("b_off")
            lo, hi = int(off_b[h]), int(off_b[h + 1])
            if hi > lo:
                parts.append({k: s.get("b_" + k, lo, hi) for k in _B_NAMES})
    empty = {"ca": np.zeros(0, U64), "cb": np.zeros(0, U64), "from_s": np.zeros(0, U64),
             "head": np.zeros(0, np.uint8), "to_s": np.zeros(0, U64), "fin": np.zeros(0, np.uint8)}
    b = _concat(parts, _B_NAMES, empty)
    ix = _lookup128(nd["ca"], nd["cb"], b["ca"], b["cb"])
    keep = ix >= 0
    ix = ix[keep]
    bt = tile[ix]
    bg = tile_group[bt] if len(bt) else np.zeros(0, np.int64)
    o3, off3 = _bucket_sort(bg, n_groups)
    cols.update({"bn_tile": bt[o3].astype(TILE_DT), "bn_nkey": nd["nkey"][ix][o3], "bn_from": b["from_s"][keep][o3],
                 "bn_head": b["head"][keep][o3], "bn_to": b["to_s"][keep][o3], "bn_fin": b["fin"][keep][o3],
                 "bn_off": off3})
    _write(work / "group" / f"h{h:04d}.sp", cols)
    return {"peak_mb": _peak_mb(), "h": h, "bans": int(keep.sum())}


def _lookup128(ka: np.ndarray, kb: np.ndarray, qa: np.ndarray, qb: np.ndarray) -> np.ndarray:
    """Index of each query in the (ka, kb)-sorted table, -1 if absent."""
    if len(qa) == 0:
        return np.zeros(0, dtype=np.int64)
    if len(ka) == 0:
        return np.full(len(qa), -1, dtype=np.int64)
    if len(ka) < 2 or (ka[1:] != ka[:-1]).all():
        i = np.minimum(np.searchsorted(ka, qa), len(ka) - 1)
        return np.where((ka[i] == qa) & (kb[i] == qb), i, -1).astype(np.int64)
    table = {(int(a), int(b)): i for i, (a, b) in enumerate(zip(ka.tolist(), kb.tolist()))}
    return np.array([table.get((int(a), int(b)), -1) for a, b in zip(qa.tolist(), qb.tolist())], dtype=np.int64)


# --------------------------------------------------------------------------------------------- stage 3: edges
_O_NAMES = ["tile", "ekey", "pkey", "rkey", "segh", "fwd", "ident", "named", "cls", "flags", "length", "spd", "bs",
            "be", "am", "vr", "src_nkey", "dst_nkey", "dst_tile"]
_I_NAMES = ["tile", "ekey", "pkey", "segh", "fwd", "ident", "named", "cls", "flags", "length", "be", "dst_nkey"]
_LIGHT_O = ["tile", "ekey", "pkey", "segh", "fwd", "ident", "named", "cls", "flags", "dst_nkey", "dst_tile", "src_nkey"]


def _edge_route(job) -> dict:
    bi, H, bnd, tile_group, part_lo, domains, C, o, ebase = job
    n_groups = int(part_lo[-1])
    work = Path(o.work)
    with _Spill(work / "map" / f"b{bi:06d}.sp") as s:
        e = {k: s.get("e_" + k) for k in _E_NAMES + ["bs", "be", "goff", "geom"] if k not in ("bs", "be")}
        e["bs"], e["be"] = s.get("e_bs"), s.get("e_be")
        r_blob, r_off = s.get("r_blob"), s.get("r_off")
        x_blob, x_off = s.get("x_blob"), s.get("x_off")
        x_edges = [json.loads(x_blob[x_off[i]:x_off[i + 1]].tobytes()) for i in range(len(x_off) - 1)]
    # piece ends of this batch -> (tile, node key)
    oes, tiles, nkeys = [], [], []
    for h in range(H):
        with _Spill(work / "route" / f"h{h:04d}.sp") as s:
            off = s.get("r_off")
            lo, hi = int(off[bi]), int(off[bi + 1])
            if hi > lo:
                oes.append(s.get("r_oe", lo, hi))
                tiles.append(s.get("r_tile", lo, hi).astype(np.int64))
                nkeys.append(s.get("r_nkey", lo, hi))
    if oes:
        r_oe, r_tile, r_nkey = np.concatenate(oes), np.concatenate(tiles), np.concatenate(nkeys)
        o_ = np.argsort(r_oe, kind="stable")
        r_oe, r_tile, r_nkey = r_oe[o_], r_tile[o_], r_nkey[o_]
    else:
        r_oe, r_tile, r_nkey = np.zeros(0, U64), np.zeros(0, np.int64), np.zeros(0, U64)
    n = len(e["eord"])
    src_i = np.searchsorted(r_oe, e["eord"])
    dst_i = np.searchsorted(r_oe, e["eord"] ^ U64(1))
    if n and (not (r_oe[np.minimum(src_i, len(r_oe) - 1)] == e["eord"]).all()
              or not (r_oe[np.minimum(dst_i, len(r_oe) - 1)] == (e["eord"] ^ U64(1))).all()):
        raise RuntimeError("internal: an edge end has no node")
    src_tile, dst_tile = r_tile[src_i], r_tile[dst_i]
    e["src_nkey"], e["dst_nkey"], e["dst_tile"] = r_nkey[src_i], r_nkey[dst_i], dst_tile
    e["tile"] = src_tile
    e["fwd"] = ((e["eord"] & U64(1)) == 0).astype(np.uint8)
    if o.snap_order:
        # the monolithic edge index (`engine.graph.build_graph` order: rows in file order, pieces, forward then
        # backward, exactly the order stage 1 appended this batch's edges in) = edges of earlier batches + rank here
        e["gix"] = (np.int64(ebase) + np.arange(n, dtype=np.int64)).astype(np.uint32)
    # owned records (full), grouped by the owner's tile group, tile-sorted inside
    g_src = tile_group[src_tile] if n else np.zeros(0, np.int64)
    order = np.lexsort((src_tile, g_src)) if n else np.zeros(0, np.int64)
    off = np.searchsorted(g_src[order], np.arange(n_groups + 1), side="left").astype(np.int64)
    # light copies for the head's tile when the head is in another tile
    m = np.flatnonzero(dst_tile != src_tile)
    g_dst = tile_group[dst_tile[m]] if len(m) else np.zeros(0, np.int64)
    o2 = m[np.lexsort((dst_tile[m], g_dst))] if len(m) else m
    i_off = np.searchsorted(np.sort(g_dst), np.arange(n_groups + 1), side="left").astype(np.int64)
    # x-edges (non-routable) by the tile of their start point
    xg = []
    for xe in x_edges:
        t = int(np.searchsorted(bnd, morton(xe["src"][0], xe["src"][1])[0], side="right"))
        xe["tile"] = t
        xg.append(int(tile_group[t]))
    xg = np.array(xg, dtype=np.int64)
    xo = np.argsort(xg, kind="stable")
    x_goff = np.searchsorted(xg[xo], np.arange(n_groups + 1), side="left").astype(np.int64)
    # one file per partition (a range of tile groups), so stage 5 deletes each partition once its groups are
    # written; a partition with no records for this batch gets no file
    e["tile"], e["dst_tile"] = src_tile.astype(TILE_DT), dst_tile.astype(TILE_DT)
    for k in range(len(part_lo) - 1):
        ga, gb = int(part_lo[k]), int(part_lo[k + 1])
        if off[gb] == off[ga] and i_off[gb] == i_off[ga] and x_goff[gb] == x_goff[ga]:
            continue
        ok_ = order[off[ga]:off[gb]]
        cols = {"o_" + c: e[c][ok_] for c in _O_NAMES + (["gix"] if o.snap_order else [])}
        cols["o_goff"], cols["o_geom"] = _ragged_take(e["goff"], e["geom"], ok_)
        cols["o_off"] = off[ga:gb + 1] - off[ga]
        ik = o2[i_off[ga]:i_off[gb]]
        cols.update({"i_" + c: e["dst_tile" if c == "tile" else c][ik] for c in _I_NAMES})
        cols["i_off"] = i_off[ga:gb + 1] - i_off[ga]
        cols["x_blob"], cols["x_off"] = _pack_strs([json.dumps(x_edges[i])
                                                    for i in xo[x_goff[ga]:x_goff[gb]].tolist()])
        cols["x_goff"] = x_goff[ga:gb + 1] - x_goff[ga]
        cols["r_blob"], cols["r_off"] = r_blob, r_off
        _write(work / "edges" / f"p{k:03d}" / f"b{bi:06d}.sp", cols)
    touched = np.flatnonzero(np.diff(off) + np.diff(i_off) + np.diff(x_goff)).astype(np.int32)
    # urban density contributions (major roads), per urban domain, grouped by cell bucket
    ucols = {"dom": [], "gx": [], "gy": [], "key": [], "len": []}
    major = np.flatnonzero(e["cls"] <= MAJOR_MAX_CLS)
    if len(major) and domains:
        goff, geom = e["goff"], e["geom"]
        mid = geom[(goff[:-1] + goff[1:]) // 2]
        cell = o.urban_radius_m
        ky = 110540.0
        for dom, lat0 in domains:
            if dom == 0:
                sel = major
            else:
                sel = major[((e["am"][major] >> np.uint64(dom)) & np.uint64(1)).astype(bool)]
            if not len(sel):
                continue
            kx = 111320.0 * math.cos(math.radians(lat0))
            ucols["dom"].append(np.full(len(sel), dom, dtype=np.int64))
            ucols["gx"].append(np.floor(mid[:, 1] * kx / cell).astype(np.int64)[sel])
            ucols["gy"].append(np.floor(mid[:, 0] * ky / cell).astype(np.int64)[sel])
            ucols["key"].append((e["eord"] if o.order == "file" else e["ekey"])[sel])
            ucols["len"].append(e["length"][sel])
    if ucols["dom"]:
        u = {k: np.concatenate(v) for k, v in ucols.items()}
    else:
        u = {"dom": np.zeros(0, np.int64), "gx": np.zeros(0, np.int64), "gy": np.zeros(0, np.int64),
             "key": np.zeros(0, U64), "len": np.zeros(0)}
    ub = ((u["gx"] * 73856093) ^ (u["gy"] * 19349663) ^ (u["dom"] * 83492791)) % C
    o3, off3 = _bucket_sort(ub, C)
    _write(work / "urb" / f"b{bi:06d}.sp", {**{"u_" + k: v[o3] for k, v in u.items()}, "u_off": off3})
    (work / "map" / f"b{bi:06d}.sp").unlink()       # nothing reads the batch after this: free its disk now
    return {"peak_mb": _peak_mb(), "bi": bi, "owned": n, "incoming": len(m), "groups": touched}


def _seq_group_sums(starts: np.ndarray, n: int, values: np.ndarray) -> np.ndarray:
    """Per group, the left-to-right float sum of its values (rows sorted by group, then by summation order),
    one numpy step per rank, so the result equals a sequential Python loop bit for bit."""
    G_ = len(starts)
    acc = np.zeros(G_)
    if n == 0:
        return acc
    counts = np.diff(np.r_[starts, n])
    gid = np.repeat(np.arange(G_), counts)
    rank = np.arange(n) - starts[gid]
    o = np.argsort(rank, kind="stable")
    rs = rank[o]
    lv = np.searchsorted(rs, np.arange(int(rs[-1]) + 2), side="left")
    for r in range(int(rs[-1]) + 1):
        sl = o[lv[r]:lv[r + 1]]
        acc[gid[sl]] += values[sl]
    return acc


def _urban_reduce(job) -> dict:
    c, n_batches, o = job
    work = Path(o.work)
    parts = []
    names = ["dom", "gx", "gy", "key", "len"]
    for bi in range(n_batches):
        with _Spill(work / "urb" / f"b{bi:06d}.sp") as s:
            off = s.get("u_off")
            lo, hi = int(off[c]), int(off[c + 1])
            if hi > lo:
                parts.append({k: s.get("u_" + k, lo, hi) for k in names})
    empty = {"dom": np.zeros(0, np.int64), "gx": np.zeros(0, np.int64), "gy": np.zeros(0, np.int64),
             "key": np.zeros(0, U64), "len": np.zeros(0)}
    u = _concat(parts, names, empty)
    ck = _pack_cells(u["dom"], u["gx"], u["gy"])
    order = np.lexsort((u["key"], ck))
    ck, key, ln = ck[order], u["key"][order], u["len"][order]
    st = np.flatnonzero(np.r_[True, ck[1:] != ck[:-1]]) if len(ck) else np.zeros(0, np.int64)
    dens = _seq_group_sums(st, len(ck), ln)
    _write(work / "cells" / f"c{c:04d}.sp", {"ck": ck[st], "dens": dens, "first": key[st]})
    return {"peak_mb": _peak_mb(), "c": c, "cells": len(st)}


def _urban_table(work: Path, C: int, domains: list[tuple[int, float]], o: _Opts, log) -> dict:
    """Merge cell sums, apply the oracle's 3x3 smoothing (same summation order), find each domain's normaliser
    and core (ties: the cell whose first contribution comes first, as the oracle's dict order)."""
    cks, dens, first = [], [], []
    for c in range(C):
        with _Spill(work / "cells" / f"c{c:04d}.sp") as s:
            cks.append(s.get("ck"))
            dens.append(s.get("dens"))
            first.append(s.get("first"))
    ck, dn, fk = np.concatenate(cks), np.concatenate(dens), np.concatenate(first)
    o_ = np.argsort(ck)
    ck, dn, fk = ck[o_], dn[o_], fk[o_]
    dom = ck >> 48
    gx = ((ck >> 24) & ((1 << 24) - 1)) - CELL_OFF
    gy = (ck & ((1 << 24) - 1)) - CELL_OFF
    sm = np.zeros(len(ck))
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            q = _pack_cells(dom, gx + dx, gy + dy)
            i = np.minimum(np.searchsorted(ck, q), max(len(ck) - 1, 0))
            v = np.where(ck[i] == q, dn[i], 0.0) if len(ck) else np.zeros(0)
            sm = sm + v
    info = {}
    cell = o.urban_radius_m
    ky = 110540.0
    for d, lat0 in domains:
        m = np.flatnonzero(dom == d)
        if not len(m):
            if o.traffic == "global":
                raise ValueError("no major roads (motorway..tertiary) in the input: the oracle's urban() is "
                                 "undefined (max of an empty sequence)")
            info[d] = None
            continue
        top = float(sm[m].max())
        ties = m[sm[m] == top]
        best = ties[np.argmin(fk[ties])]
        kx = 111320.0 * math.cos(math.radians(lat0))
        cx, cy = np.int64(gx[best]), np.int64(gy[best])
        core = ((cy + 0.5) * cell / ky, (cx + 0.5) * cell / kx)
        info[d] = {"lat0": lat0, "kx": kx, "top": top, "core": [float(core[0]), float(core[1])],
                   "cells": int(len(m))}
    _write(work / "urban.sp", {"ck": ck, "sm": sm})
    log(f"stream: urban table {len(ck)} cells over {len(domains)} domain(s)")
    return info


# --------------------------------------------------------------------------------------------- stages 4-5: tiles
def _load_group(g: int, src: tuple, H: int, work: Path, heavy: bool, snap_order: bool = False) -> dict:
    """All records of tile group `g`. `src` = (partition, its first group, the row batches that have records for
    `g`): only those batches' spill files are opened, one at a time."""
    part, g0, batches = src
    nodes, bans, own, inc = [], [], [], []
    rules_all: list[str] = []
    x_all: list[dict] = []
    for h in range(H):
        with _Spill(work / "group" / f"h{h:04d}.sp") as s:
            off = s.get("nd_off")
            lo, hi = int(off[g]), int(off[g + 1])
            if hi > lo:
                nodes.append({k: s.get("nd_" + k, lo, hi) for k in ("tile", "nkey", "lat", "lon")})
                nodes[-1]["tile"] = nodes[-1]["tile"].astype(np.int64)
            off = s.get("bn_off")
            lo, hi = int(off[g]), int(off[g + 1])
            if hi > lo:
                bans.append({k: s.get("bn_" + k, lo, hi) for k in ("tile", "nkey", "from", "head", "to", "fin")})
                bans[-1]["tile"] = bans[-1]["tile"].astype(np.int64)
    o_names = (_O_NAMES + (["gix"] if snap_order else [])) if heavy else _LIGHT_O
    j = g - g0
    for bi in batches:
        with _Spill(work / "edges" / f"p{part:03d}" / f"b{int(bi):06d}.sp") as s:
            off = s.get("o_off")
            lo, hi = int(off[j]), int(off[j + 1])
            if hi > lo:
                p = {k: s.get("o_" + k, lo, hi) for k in o_names}
                p["tile"], p["dst_tile"] = p["tile"].astype(np.int64), p["dst_tile"].astype(np.int64)
                if heavy:
                    goff = s.get("o_goff", lo, hi + 1)
                    p["geom"] = s.get("o_geom", int(goff[0]), int(goff[-1]))
                    p["glen"] = np.diff(goff)
                    vr = p["vr"]
                    if (vr >= 0).any():
                        r_off = s.get("r_off")
                        base = len(rules_all)
                        used = np.unique(vr[vr >= 0])
                        remap = np.full(int(used.max()) + 1, -1, dtype=np.int32)
                        remap[used] = np.arange(base, base + len(used), dtype=np.int32)
                        rules_all.extend(s.get("r_blob", int(r_off[u]), int(r_off[u + 1])).tobytes().decode()
                                         for u in used.tolist())
                        p["vr"] = np.where(vr >= 0, remap[np.maximum(vr, 0)], -1).astype(np.int32)
                own.append(p)
            off = s.get("i_off")
            lo, hi = int(off[j]), int(off[j + 1])
            if hi > lo:
                inc.append({k: s.get("i_" + k, lo, hi) for k in _I_NAMES})
                inc[-1]["tile"] = inc[-1]["tile"].astype(np.int64)
            if heavy:
                xgo = s.get("x_goff")
                if xgo[j + 1] > xgo[j]:
                    x_off = s.get("x_off", int(xgo[j]), int(xgo[j + 1]) + 1)
                    blob = s.get("x_blob", int(x_off[0]), int(x_off[-1])).tobytes()
                    x_all.extend(json.loads(blob[x_off[i] - x_off[0]:x_off[i + 1] - x_off[0]])
                                 for i in range(len(x_off) - 1))

    def cat(parts, names):
        if not parts:
            return None
        return {k: np.concatenate([p[k] for p in parts]) for k in names}
    out = {"nodes": cat(nodes, ("tile", "nkey", "lat", "lon")),
           "bans": cat(bans, ("tile", "nkey", "from", "head", "to", "fin")),
           "own": cat(own, o_names + (["geom", "glen"] if heavy else [])),
           "inc": cat(inc, _I_NAMES), "rules": rules_all, "x": x_all}
    return out


def _slice_by_tile(d: dict | None, tiles: range) -> dict:
    """Per tile, the row indices of `d` (any order)."""
    out = {t: np.zeros(0, np.int64) for t in tiles}
    if d is None or not len(d["tile"]):
        return out
    o = np.argsort(d["tile"], kind="stable")
    ts = d["tile"][o]
    for t in tiles:
        lo, hi = np.searchsorted(ts, t, "left"), np.searchsorted(ts, t, "right")
        out[t] = o[lo:hi]
    return out


def _take(d: dict | None, ix: np.ndarray, names) -> dict:
    return {k: d[k][ix] for k in names} if d is not None else None


def _tile_core(t: int, nd: dict, own: dict, inc: dict, bans: dict) -> dict:
    """Everything that depends only on the tile's own records: local orders, arcs, ghosts, node context.
    Arrays mirror `Router._build_turns` and `CostModel._node_context`, restricted to this tile's nodes."""
    # nodes, by key
    no = np.argsort(nd["nkey"], kind="stable")
    nkeys = nd["nkey"][no]
    N_ = len(nkeys)
    if N_ > 1 and not (nkeys[1:] != nkeys[:-1]).all():
        raise ValueError("node_key collision")

    def node_ix(keys):
        i = np.minimum(np.searchsorted(nkeys, keys), max(N_ - 1, 0))
        if len(keys) and not (nkeys[i] == keys).all():
            raise RuntimeError(f"internal: tile {t}: edge end without a node")
        return i.astype(np.int64)

    # owned edges, by key
    eo = np.argsort(own["ekey"], kind="stable")
    ek = own["ekey"][eo]
    E = len(ek)
    if E > 1 and not (ek[1:] != ek[:-1]).all():
        raise ValueError("edge_key collision or duplicate (segment, piece, direction)")
    src_local = node_ix(own["src_nkey"][eo])
    # incoming side: owned edges whose head is here, then foreign edges (by key)
    here = np.flatnonzero(own["dst_tile"][eo] == t)
    fo = np.argsort(inc["ekey"], kind="stable") if len(inc["ekey"]) else np.zeros(0, np.int64)
    F = len(fo)
    in_dst = np.concatenate([node_ix(own["dst_nkey"][eo][here]), node_ix(inc["dst_nkey"][fo])])
    in_pkey = np.concatenate([own["pkey"][eo][here], inc["pkey"][fo]])
    in_segh = np.concatenate([own["segh"][eo][here], inc["segh"][fo]])
    in_fwd = np.concatenate([own["fwd"][eo][here], inc["fwd"][fo]]).astype(bool)
    n_in = len(here) + F
    # arcs (Router._build_turns on this tile's nodes)
    counts = np.bincount(src_local, minlength=N_)
    start = np.concatenate([[0], np.cumsum(counts)])
    out_sorted = np.argsort(src_local, kind="stable")
    k = counts[in_dst]
    rep_in = np.repeat(np.arange(n_in), k)
    base = np.repeat(start[in_dst], k)
    offs = np.arange(len(rep_in)) - np.repeat(np.cumsum(k) - k, k)
    rep_out = out_sorted[base + offs]
    own_pkey = own["pkey"][eo]
    same_piece = in_pkey[rep_in] == own_pkey[rep_out]
    dead_end = np.repeat(k, k) <= 1
    keep = ~same_piece | dead_end
    n_bans = 0
    if bans is not None and len(bans["nkey"]):
        bv = node_ix(bans["nkey"])
        own_segh, own_fwd = own["segh"][eo], own["fwd"][eo].astype(bool)
        cand_in = np.flatnonzero(np.isin(in_segh, bans["from"]))
        cand_out = np.flatnonzero(np.isin(own_segh, bans["to"]))
        in_by: dict = {}
        for i in cand_in.tolist():
            in_by.setdefault((int(in_dst[i]), int(in_segh[i])), []).append(i)
        out_by: dict = {}
        for j in cand_out.tolist():
            out_by.setdefault((int(src_local[j]), int(own_segh[j])), []).append(j)
        pairs = set()
        for v, fs, hd, ts, fn in zip(bv.tolist(), bans["from"].tolist(), bans["head"].tolist(),
                                     bans["to"].tolist(), bans["fin"].tolist()):
            for fe in in_by.get((v, fs), ()):
                if hd and (hd == 1) != bool(in_fwd[fe]):
                    continue
                for te in out_by.get((v, ts), ()):
                    if fn and (fn == 1) != bool(own_fwd[te]):
                        continue
                    pairs.add((fe, te))
        n_bans = len(pairs)
        if pairs:
            bp = np.array(sorted(pairs), dtype=np.int64)
            keep &= ~np.isin(rep_in * (E + 1) + rep_out, bp[:, 0] * (E + 1) + bp[:, 1])
    t_in, t_out = rep_in[keep], rep_out[keep]
    has_arcs = np.bincount(t_in, minlength=n_in) > 0
    # ghosts: foreign incoming edges with at least one arc here, by key (fo is key-sorted)
    gmask = has_arcs[len(here):]
    ghost_rank = np.cumsum(gmask) - 1
    slot = np.concatenate([here, E + ghost_rank]).astype(np.int64)
    ghosts = fo[gmask]
    # node context (CostModel._node_context): distinct roads / arterials per node, plus ramp terminals
    cls_o, fl_o, nm_o = own["cls"][eo], own["flags"][eo], own["named"][eo].astype(bool)
    cls_i = np.concatenate([cls_o[here], inc["cls"][fo]])
    fl_i = np.concatenate([fl_o[here], inc["flags"][fo]])
    nm_i = np.concatenate([nm_o[here], inc["named"][fo].astype(bool)])
    id_i = np.concatenate([own["ident"][eo][here], inc["ident"][fo]])
    nodes_all = np.concatenate([src_local, in_dst])
    ids_all = np.concatenate([own["ident"][eo], id_i])
    cls_all = np.concatenate([cls_o, cls_i])
    fl_all = np.concatenate([fl_o, fl_i])
    nm_all = np.concatenate([nm_o, nm_i])
    real = (cls_all <= G.LIVING) | ((cls_all == G.SERVICE) & ((fl_all & G.F_PARKING) == 0) & nm_all)
    real &= (fl_all & G.F_LINK) == 0
    arterial = real & (cls_all <= G.TERTIARY) & (cls_all != G.MOTORWAY)

    def count(mask):
        nn, ii = nodes_all[mask], ids_all[mask]
        if not len(nn):
            return np.zeros(N_, dtype=np.int64)
        o2 = np.lexsort((ii, nn))
        nn, ii = nn[o2], ii[o2]
        new = np.r_[True, (nn[1:] != nn[:-1]) | (ii[1:] != ii[:-1])]
        return np.bincount(nn[new], minlength=N_)
    roads, arts = count(real), count(arterial)
    link = (fl_all & G.F_LINK) > 0
    lk = np.bincount(nodes_all[link], minlength=N_) > 0
    roads = roads + lk
    arts = arts + (lk & (arts >= 1))
    return {"no": no, "nkeys": nkeys, "eo": eo, "ek": ek, "src_local": src_local, "here": here, "fo": fo,
            "in_dst": in_dst, "t_in": t_in, "t_out": t_out, "slot": slot, "ghosts": ghosts, "has_arcs": has_arcs,
            "n_bans": n_bans, "roads": roads, "arts": arts}


def _group_tiles(g: int, tile_group: np.ndarray) -> range:
    ts = np.flatnonzero(tile_group == g)
    return range(int(ts[0]), int(ts[-1]) + 1) if len(ts) else range(0)


def _empty_own(heavy: bool) -> dict:
    d = {"tile": np.zeros(0, np.int64), "ekey": np.zeros(0, U64), "pkey": np.zeros(0, U64),
         "rkey": np.zeros(0, U64), "segh": np.zeros(0, U64), "ident": np.zeros(0, U64),
         "named": np.zeros(0, np.uint8), "cls": np.zeros(0, np.int8), "flags": np.zeros(0, np.int32),
         "length": np.zeros(0), "spd": np.zeros(0), "bs": np.zeros(0), "be": np.zeros(0),
         "am": np.zeros(0, np.uint64), "vr": np.zeros(0, np.int32), "src_nkey": np.zeros(0, U64),
         "dst_nkey": np.zeros(0, U64), "dst_tile": np.zeros(0, np.int64), "fwd": np.zeros(0, np.uint8),
         "gix": np.zeros(0, np.uint32)}
    if heavy:
        d["geom"] = np.zeros((0, 2))
        d["glen"] = np.zeros(0, np.int64)
    return d


def _empty_inc() -> dict:
    return {"tile": np.zeros(0, np.int64), "ekey": np.zeros(0, U64), "pkey": np.zeros(0, U64),
            "segh": np.zeros(0, U64), "fwd": np.zeros(0, np.uint8), "ident": np.zeros(0, U64),
            "named": np.zeros(0, np.uint8), "cls": np.zeros(0, np.int8), "flags": np.zeros(0, np.int32),
            "length": np.zeros(0), "be": np.zeros(0), "dst_nkey": np.zeros(0, U64)}


def _group_records(g, tile_group, src, H, work, heavy, snap_order=False):
    d = _load_group(g, src, H, work, heavy, snap_order)
    tiles = _group_tiles(g, tile_group)
    per = {"nodes": _slice_by_tile(d["nodes"], tiles), "own": _slice_by_tile(d["own"], tiles),
           "inc": _slice_by_tile(d["inc"], tiles), "bans": _slice_by_tile(d["bans"], tiles)}
    return d, tiles, per


def _tile_index(job) -> dict:
    g, tile_group, src, H, o = job
    work = Path(o.work)
    d, tiles, per = _group_records(g, tile_group, src, H, work, heavy=False)
    keys, offs, gkeys, goffs, n_edges = [], [0], [], [0], []
    for t in tiles:
        c = _tile_core(t, _take(d["nodes"], per["nodes"][t], ("nkey",)) or {"nkey": np.zeros(0, U64)},
                       _take(d["own"], per["own"][t], d["own"].keys()) if d["own"] else _empty_own(False),
                       _take(d["inc"], per["inc"][t], _I_NAMES) if d["inc"] else _empty_inc(),
                       _take(d["bans"], per["bans"][t], ("nkey", "from", "head", "to", "fin")))
        keys.append(c["ek"])
        offs.append(offs[-1] + len(c["ek"]))
        gk = d["inc"]["ekey"][per["inc"][t]][c["ghosts"]] if len(c["ghosts"]) else np.zeros(0, U64)
        gkeys.append(gk)
        goffs.append(goffs[-1] + len(gk))
        n_edges.append(len(c["ek"]))
    _write(work / "index" / f"g{g:05d}.sp",
           {"keys": np.concatenate(keys) if keys else np.zeros(0, U64), "off": np.array(offs, dtype=np.int64),
            "gkeys": np.concatenate(gkeys) if gkeys else np.zeros(0, U64), "goff": np.array(goffs, dtype=np.int64)},
           {"first_tile": tiles.start if len(tiles) else 0})
    return {"peak_mb": _peak_mb(), "g": g, "tiles": len(tiles)}


class _Index:
    """Per-process cache of tile-group index files (owned keys and ghost keys of each tile)."""

    def __init__(self, work: Path, tile_group: np.ndarray):
        self.work, self.tile_group, self.cache = work, tile_group, {}

    def tile(self, t: int):
        g = int(self.tile_group[t])
        if g not in self.cache:
            if len(self.cache) > 64:
                self.cache.clear()
            with _Spill(self.work / "index" / f"g{g:05d}.sp") as s:
                self.cache[g] = (s.header["first_tile"], s.get("keys"), s.get("off"), s.get("gkeys"), s.get("goff"))
        first, keys, off, gkeys, goff = self.cache[g]
        i = t - first
        return keys[off[i]:off[i + 1]], gkeys[goff[i]:goff[i + 1]]


def _lookup_sorted(sorted_keys: np.ndarray, q: np.ndarray) -> np.ndarray:
    if not len(sorted_keys):
        return np.full(len(q), -1, dtype=np.int64)
    i = np.minimum(np.searchsorted(sorted_keys, q), len(sorted_keys) - 1)
    return np.where(sorted_keys[i] == q, i, -1).astype(np.int64)


def _traffic(geom, goff, am, ctx, urban_ck, urban_sm):
    """urban, inbound, dist_core_km: `build._traffic_columns` per traffic domain (same expressions)."""
    E = len(goff) - 1
    urban, inbound, dist = np.zeros(E), np.zeros(E), np.zeros(E)
    if E == 0:
        return urban, inbound, dist
    mid_all = geom[(goff[:-1] + goff[1:]) // 2]
    if ctx["traffic"] == "global":
        groups = [(0, np.arange(E))]
    else:
        dom = np.zeros(E, dtype=np.int64)
        for d in range(ctx["n_domains"] - 1, 0, -1):     # lowest anchor bit wins
            dom[((am >> np.uint64(d)) & np.uint64(1)).astype(bool)] = d
        groups = [(d, np.flatnonzero(dom == d)) for d in range(1, ctx["n_domains"])]
    cell, ky, gamma = ctx["urban_radius_m"], 110540.0, ctx["urban_gamma"]
    for d, sel in groups:
        info = ctx["urban"].get(d)
        if info is None or not len(sel):
            continue
        whole = len(sel) == E
        mid = mid_all if whole else mid_all[sel]
        gx = np.floor(mid[:, 1] * info["kx"] / cell).astype(np.int64)
        gy = np.floor(mid[:, 0] * ky / cell).astype(np.int64)
        q = _pack_cells(np.full(len(gx), d, dtype=np.int64), gx, gy)
        i = np.minimum(np.searchsorted(urban_ck, q), max(len(urban_ck) - 1, 0))
        vals = np.where(urban_ck[i] == q, urban_sm[i], 0.0) / info["top"]
        u = np.clip(vals, 0, 1) ** gamma
        clat, clon = info["core"]
        s0 = goff[:-1] if whole else goff[:-1][sel]
        s1 = goff[1:] - 1 if whole else (goff[1:] - 1)[sel]
        to_core = G.bearing(mid[:, 0], mid[:, 1], clat, clon)
        heading = G.bearing(geom[s0, 0], geom[s0, 1], geom[s1, 0], geom[s1, 1])
        ib = np.cos(np.radians(heading - to_core))
        dc = G.haversine(mid[:, 0], mid[:, 1], clat, clon) / 1000.0
        if whole:
            urban, inbound, dist = u, ib, dc
        else:
            urban[sel], inbound[sel], dist[sel] = u, ib, dc
    return urban, inbound, dist


def _tile_write(job) -> dict:
    g, tile_group, src, H, o, ctx = job
    work = Path(o.work)
    out_dir = Path(ctx["out_dir"])
    d, tiles, per = _group_records(g, tile_group, src, H, work, heavy=True, snap_order=o.snap_order)
    index = _Index(work, tile_group)
    with _Spill(work / "urban.sp") as s:
        urban_ck, urban_sm = s.get("ck"), s.get("sm")
    own_all = d["own"] if d["own"] is not None else _empty_own(True)
    goff_all = np.zeros(len(own_all["glen"]) + 1, dtype=np.int64)
    np.cumsum(own_all["glen"], out=goff_all[1:])
    rules_all = d["rules"]
    x_tile: dict[int, list] = {}
    for xe in d["x"]:
        x_tile.setdefault(int(xe["tile"]), []).append(xe)
    metas, orders, stats = [], [], {"arcs": 0, "cross": 0, "bans": 0, "x_edges": 0}
    for t in tiles:
        nd = _take(d["nodes"], per["nodes"][t], ("nkey", "lat", "lon")) or \
            {"nkey": np.zeros(0, U64), "lat": np.zeros(0), "lon": np.zeros(0)}
        oix = per["own"][t]
        own = {k: v[oix] for k, v in own_all.items() if k not in ("geom", "glen")}
        inc = _take(d["inc"], per["inc"][t], _I_NAMES) if d["inc"] is not None else _empty_inc()
        bans = _take(d["bans"], per["bans"][t], ("nkey", "from", "head", "to", "fin"))
        c = _tile_core(t, nd, own, inc, bans)
        eo, ek, here = c["eo"], c["ek"], c["here"]
        E, Gn = len(ek), len(c["ghosts"])
        goff, geom = _ragged_take(goff_all, own_all["geom"], oix[eo])
        dst_tile = own["dst_tile"][eo]
        rkey = own["rkey"][eo]
        # cross-tile slots and reverse locals, from the head tile's index
        dst_slot = np.full(E, NONE32, dtype=np.int64)
        has_here = c["has_arcs"][:len(here)]
        dst_slot[here[has_here]] = here[has_here]
        rev_local = np.full(E, NONE32, dtype=np.int64)
        has_rev = rkey != 0
        m_local = has_rev & (dst_tile == t)
        rev_local[m_local] = _lookup_sorted(ek, rkey[m_local])
        away = np.flatnonzero(dst_tile != t)
        if len(away):
            for u in np.unique(dst_tile[away]).tolist():
                m = away[dst_tile[away] == u]
                ukeys, ugkeys = index.tile(int(u))
                gi = _lookup_sorted(ugkeys, ek[m])
                dst_slot[m] = np.where(gi >= 0, len(ukeys) + gi, NONE32)
                mr = m[has_rev[m]]
                if len(mr):
                    ri = _lookup_sorted(ukeys, rkey[mr])
                    if (ri < 0).any():
                        raise RuntimeError("internal: reverse edge missing from its tile")
                    rev_local[mr] = ri
        if (rev_local[has_rev] < 0).any():
            raise RuntimeError("internal: reverse edge missing from its tile")
        # arcs, in-slot then out-local order
        a_slot, a_out = c["slot"][c["t_in"]], c["t_out"]
        oo = np.lexsort((a_out, a_slot))
        a_slot, a_out = a_slot[oo], a_out[oo]
        arc_off = np.zeros(E + Gn + 1, dtype=np.int64)
        arc_off[1:] = np.cumsum(np.bincount(a_slot, minlength=E + Gn))
        cross = int((c["t_in"] >= len(here)).sum())
        # vehicle rules (interned per tile, edges in key order, then x-edges)
        rules_table, rules_index = [], {}

        def intern(s):
            if s not in rules_index:
                rules_index[s] = len(rules_table)
                rules_table.append(json.loads(s))
            return rules_index[s]
        vr = own["vr"][eo]
        vref = np.full(E, -1, dtype=np.int32)
        for i in np.flatnonzero(vr >= 0).tolist():
            vref[i] = intern(rules_all[int(vr[i])])
        xs = sorted(x_tile.get(t, []), key=lambda x: (x["seg"], x["piece"], x["forward"]))
        x_ref = [intern(json.dumps(x["rules"], sort_keys=True, separators=(",", ":"))) if x["rules"] else -1
                 for x in xs]
        urban, inbound, dist_core = _traffic(geom, goff, own["am"][eo], ctx, urban_ck, urban_sm)
        gsel = c["ghosts"]
        ghost_dst = c["in_dst"][len(here):][c["has_arcs"][len(here):]]
        no = c["no"]
        extent = ([float(geom[:, 0].min()), float(geom[:, 0].max()), float(geom[:, 1].min()),
                   float(geom[:, 1].max())] if E else [])
        cols = {
            "node_key": c["nkeys"], "node_lat": nd["lat"][no], "node_lon": nd["lon"][no],
            "node_roads": c["roads"].astype(np.uint8), "node_arterials": c["arts"].astype(np.uint8),
            "edge_key": ek, "piece_key": own["pkey"][eo], "rev_key": np.where(has_rev, rkey, 0).astype(U64),
            "rev_tile": np.where(has_rev, dst_tile, NONE32).astype(np.uint32),
            "rev_local": rev_local.astype(np.uint32),
            "src_node": c["src_local"].astype(np.uint32),
            "dst_tile": dst_tile.astype(np.uint32), "dst_slot": dst_slot.astype(np.uint32),
            "dst_node_key": own["dst_nkey"][eo],
            "length_m": own["length"][eo], "cls": own["cls"][eo].astype(np.int8),
            "flags": own["flags"][eo].astype(np.int32), "speed_limit_kph": own["spd"][eo],
            "bearing_start": own["bs"][eo], "bearing_end": own["be"][eo],
            "urban": urban, "inbound": inbound, "dist_core_km": dist_core,
            "geom_off": goff, "geom": geom if E else np.zeros((0, 2)), "vehicle_ref": vref,
            "ghost_key": inc["ekey"][gsel].astype(U64), "ghost_cls": inc["cls"][gsel].astype(np.int8),
            "ghost_flags": inc["flags"][gsel].astype(np.int32), "ghost_length_m": inc["length"][gsel],
            "ghost_bearing_end": inc["be"][gsel], "ghost_dst_node": ghost_dst.astype(np.uint32),
            "arc_off": arc_off, "arc_out": a_out.astype(np.uint32), "arc_in": a_slot.astype(np.uint32),
            "x_edge_key": np.array([edge_key(x["seg"], x["piece"], x["forward"]) for x in xs], dtype=U64),
            "x_piece_key": np.array([piece_key(x["seg"], x["piece"]) for x in xs], dtype=U64),
            "x_length_m": np.array([x["length_m"] for x in xs], dtype=np.float64),
            "x_cls": np.array([x["cls"] for x in xs], dtype=np.int8),
            "x_src": np.array([x["src"] for x in xs], dtype=np.float64).reshape(-1, 2),
            "x_dst": np.array([x["dst"] for x in xs], dtype=np.float64).reshape(-1, 2),
            "x_vehicle_ref": np.array(x_ref, dtype=np.int32),
        }
        header = {"data_version": ctx["data_version"], "tile_id": t,
                  "counts": {"nodes": len(no), "edges": E, "ghosts": Gn, "arcs": int(len(a_out)), "x_edges": len(xs)},
                  "vehicle_rules": rules_table}
        blob = encode_tile(header, cols)
        name = f"tiles/{t:05d}.otile"
        tmp = out_dir / (name + ".tmp")
        tmp.write_bytes(blob)
        os.replace(tmp, out_dir / name)
        meta = {"id": t, "file": name, "bytes": len(blob), "sha256": sha256_bytes(blob), "nodes": len(no),
                "edges": E, "ghosts": Gn, "arcs": int(len(a_out)), "x_edges": len(xs), "extent": extent}
        if ctx["tile_lat0"]:
            meta["proj_lat0"] = float(np.median(nd["lat"])) if len(no) else None
        metas.append(meta)
        if o.snap_order:  # snap.write_snap_order's file for this tile: owned edges' monolithic indices, key order
            orders.append(write_order_tile(out_dir, t, own["gix"][eo]))
        stats["arcs"] += int(len(a_out))
        stats["cross"] += cross
        stats["bans"] += c["n_bans"]
        stats["x_edges"] += len(xs)
        del blob, cols
    return {"peak_mb": _peak_mb(), "g": g, "metas": metas, "orders": orders, **stats}


# --------------------------------------------------------------------------------------------- driver
def _inputs(src) -> list[Path]:
    if isinstance(src, (list, tuple)):
        return [Path(p) for p in src]
    p = Path(src)
    if p.is_dir():
        files = sorted(p.glob("*.parquet"))
        if not files:
            raise FileNotFoundError(f"{p}: no *.parquet files")
        return files
    return [p]


def _dup_check(files: list[Path], name: str, chunk: int, what: str) -> int:
    """Global uniqueness of a 64-bit key column (sorted per file), in value-range parts. Files are read one at a
    time (O(1) open descriptors whatever the number of files): one pass finds each file's part boundaries,
    then each part reads one slice per file."""
    cols = [_col_info(f, (name,))[name] for f in files]
    total = sum(c[2] for c in cols)
    parts = max(1, -(-total // max(chunk, 1)))
    q = np.array([int((i * (1 << 64)) // parts) for i in range(1, parts)], dtype=U64)
    cut = np.zeros((len(files), parts + 1), dtype=np.int64)      # cut[i, p]: first row of file i in part p
    for i, (f, c) in enumerate(zip(files, cols)):
        if c[2] and len(q):
            cut[i, 1:-1] = np.searchsorted(_read_col(f, c), q, side="left")
        cut[i, -1] = c[2]
    for p in range(parts):
        got = [_read_col(f, c, int(cut[i, p]), int(cut[i, p + 1])) for i, (f, c) in enumerate(zip(files, cols))
               if cut[i, p + 1] > cut[i, p]]
        if got:
            k = np.sort(np.concatenate(got))
            if len(k) > 1 and (k[1:] == k[:-1]).any():
                raise ValueError(what)
    return total


def _sizes(memory_mb: int, workers: int, n_rows: int) -> dict:
    """Derive batch rows, bucket counts and chunk sizes from the memory budget. Per-worker share and per-record
    costs are conservative measured figures (docs/tile-usage.md); the result does not depend on input size
    except through the *number* of buckets/batches."""
    per = memory_mb * 1_000_000 // (workers + 1)
    batch_rows = int(min(50_000, max(1_000, per // 30_000)))
    ends_est = n_rows * 4
    H = int(max(workers, -(-ends_est * 600 // per)))
    C = int(max(workers, -(-n_rows * 200 // per)))
    group_edges = int(max(2_000, per // 2_500))
    chunk = int(max(100_000, per // 64))
    return {"per_worker": per, "batch_rows": batch_rows, "H": H, "C": C, "group_edges": group_edges, "chunk": chunk,
            "parts": 8}


def build_tiles_streaming(segments_parquet, out_dir, *, params: Params | None = None,
                          tile_target_edges: int = 15000, boundaries=None, data_version: str | None = None,
                          workers: int | None = None, memory_mb: int = 2048, work_dir=None, order: str = "canonical",
                          traffic: str = "global", anchors=None, national: bool = False, keep_work: bool = False,
                          tuning: dict | None = None, profile=None, snap_order: bool = False, log=print) -> dict:
    """Overture segments parquet (a file, a list of files, or a directory of *.parquet read in name order)
    -> tile package, in bounded memory. Returns the manifest dict (build statistics in `.build_stats`
    of the returned dict are not part of the manifest).

    Defaults reproduce `build_tiles_from_parquet` byte for byte. `national=True` is the versioned preset
    national@1: `order="canonical"`, `traffic="anchored"` (anchors default to `opennav.data.regions.REGIONS`)
    and per-tile projection latitudes in the manifest. `tuning` overrides derived sizes (batch_rows, H, C,
    group_edges, chunk); tests use it to force many small batches, buckets and groups. `profile`: the access
    profile of the package (an `engine.access.Profile` or its key; default car@1), as
    `build_tiles_from_parquet(profile=...)`.

    `snap_order=True` also writes the optional snap-order sidecar (`snap-order/`, `snap-order.json`), byte for
    byte what `snap.write_snap_order(build_graph(segments_parquet), out_dir)` writes, without the graph: each
    edge's monolithic index is its batch's edge offset plus its rank in the batch (4 bytes per edge in the
    stage 3 spills). Any snap-order sidecar already in `out_dir` is removed (it belonged to the old package)."""
    t_start = time.perf_counter()
    if national:
        order, traffic = "canonical", "anchored"
        if anchors is None:
            from ..data.regions import REGIONS
            anchors = sorted(REGIONS.items())
    if order not in ("file", "canonical"):
        raise ValueError("order must be 'file' or 'canonical'")
    if traffic not in ("global", "anchored"):
        raise ValueError("traffic must be 'global' or 'anchored'")
    anchors = list(anchors or [])
    if traffic == "anchored" and not anchors:
        raise ValueError("traffic='anchored' needs at least one anchor (name, (west, south, east, north))")
    if len(anchors) > MAX_ANCHORS:
        raise ValueError(f"at most {MAX_ANCHORS} anchors")
    params = params or Params.load()
    files = _inputs(segments_parquet)
    out_dir = Path(out_dir)
    workers = int(workers or os.cpu_count() or 1)
    n_rows = sum(pq.ParquetFile(f).metadata.num_rows for f in files)
    sz = _sizes(memory_mb, workers, n_rows)
    sz.update(tuning or {})
    work = Path(work_dir) if work_dir else out_dir.with_name(out_dir.name + ".work")
    if work.exists():
        shutil.rmtree(work)
    for sub in ("map", "nodes", "route", "group", "edges", "urb", "cells", "index"):
        (work / sub).mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "tiles").mkdir(exist_ok=True)
    for old in (out_dir / "tiles").glob("*.otile"):
        old.unlink()
    if (out_dir / MANIFEST).exists():
        (out_dir / MANIFEST).unlink()
    (out_dir / ORDER_INDEX).unlink(missing_ok=True)     # index first: a sidecar without it is never read
    if (out_dir / ORDER_DIR).exists():
        shutil.rmtree(out_dir / ORDER_DIR)
    if snap_order:
        (out_dir / ORDER_DIR).mkdir()
    profile_key = A.get_profile(profile if isinstance(profile, str) else profile.key).key if profile else "car@1"
    o = _Opts(work, order, traffic, anchors, sz["H"], params, profile_key, snap_order)
    timings = {}
    pool = (ProcessPoolExecutor(max_workers=workers, mp_context=get_context("spawn")) if workers > 1
            else _Inline())
    try:
        # ---- 1 map
        t0 = time.perf_counter()
        batch_starts, futs, map_stats = [], deque(), []
        row_base = 0
        bi = 0
        for f in files:
            # pre_buffer=False: with pre-buffering (the pyarrow default) the reader keeps every column chunk it
            # has read for the life of the ParquetFile, so the driver grew by ~2.6 MB per batch on the Lower 48
            # (12.5 GB, 4,111 batches: >13 GB private, MemoryError). Without it the driver stays flat.
            pf = pq.ParquetFile(f, pre_buffer=False)
            names = set(pf.schema_arrow.names)
            cols = [c for c in COLUMNS if c in names]
            if traffic == "anchored" and "bbox" in names:
                cols.append("bbox")
            for batch in pf.iter_batches(batch_size=sz["batch_rows"], columns=cols):
                batch_starts.append(row_base)
                futs.append(pool.submit(_map_batch, (bi, row_base, batch, o)))
                row_base += batch.num_rows
                bi += 1
                del batch
                while len(futs) >= workers + 2:
                    map_stats.append(futs.popleft().result())
            del pf
        while futs:
            map_stats.append(futs.popleft().result())
        n_batches = bi
        n_edges = sum(s["edges"] for s in map_stats)
        timings["map"] = time.perf_counter() - t0
        log(f"stream: map {row_base} rows in {n_batches} batches -> {n_edges} edges ({timings['map']:.1f} s)")
        if n_edges == 0:
            raise ValueError("no drivable edges in the input")
        if snap_order and n_edges > 0xFFFFFFFF:
            raise ValueError("snap_order: more edges than a uint32 edge index can hold")
        # edges of the batches before each batch (the monolithic index of its first edge)
        ebase = np.zeros(n_batches + 1, dtype=np.int64)
        for s_ in map_stats:
            ebase[s_["bi"] + 1] = s_["edges"]
        np.cumsum(ebase, out=ebase)
        peaks, disk = {"map": map_stats}, {}
        main_mb = {"map": _main_mb()}
        disk["after_map"] = _dir_bytes(work)
        mapf = [work / "map" / f"b{i:06d}.sp" for i in range(n_batches)]
        _dup_check(mapf, "e_ksorted", sz["chunk"], "edge_key collision or duplicate (segment, piece, direction)")
        # ---- 2 nodes
        t0 = time.perf_counter()
        node_stats = list(pool.map(_node_reduce, [(h, n_batches, o) for h in range(sz["H"])]))
        peaks["nodes"] = node_stats
        nodef = [work / "nodes" / f"h{h:04d}.sp" for h in range(sz["H"])]
        main_mb["edge_key_check"] = _main_mb()
        n_nodes = _dup_check(nodef, "nk_sorted", sz["chunk"], "node_key collision")
        lat0, _ = _median(nodef, "lat_d0")
        domains = [(0, lat0)] if traffic == "global" else []
        dom_info = [{"domain": 0, "name": "all", "lat0": lat0}]
        if traffic == "anchored":
            for dd, (nm, bb) in enumerate(o.anchors, start=1):
                m, n_anchor_nodes = _median(nodef, f"lat_d{dd}")
                dom_info.append({"domain": dd, "name": nm, "bbox": list(bb), "lat0": m, "nodes": n_anchor_nodes})
                if m is not None:
                    domains.append((dd, m))
        if boundaries is None:
            bnd = _plan(nodef, tile_target_edges, sz["chunk"])
        else:
            bnd = np.array(sorted(int(b) for b in boundaries), dtype=U64)
        n_t = len(bnd) + 1
        tile_w = np.zeros(n_t, dtype=np.int64)
        for f in nodef:
            with _Spill(f) as s:
                pc, pw = s.get("pc"), s.get("pw")
            tile_w += np.bincount(np.searchsorted(bnd, pc, side="right"), weights=pw, minlength=n_t).astype(np.int64)
        cap = max(1, min(sz["group_edges"], -(-n_edges // (2 * workers))))
        tile_group = np.zeros(n_t, dtype=np.int64)
        gcur, acc = 0, 0
        for t in range(n_t):
            if acc and acc + tile_w[t] > cap:
                gcur += 1
                acc = 0
            tile_group[t] = gcur
            acc += int(tile_w[t])
        n_groups = gcur + 1
        # edge spills are split into partitions (ranges of tile groups) so stage 5 frees each one early
        n_parts = max(1, min(int(sz["parts"]), n_groups))
        part_of = (np.arange(n_groups) * n_parts) // n_groups
        part_lo = np.searchsorted(part_of, np.arange(n_parts + 1), side="left")
        for k in range(n_parts):
            (work / "edges" / f"p{k:03d}").mkdir(exist_ok=True)
        main_mb["plan"] = _main_mb()
        timings["nodes"] = time.perf_counter() - t0
        log(f"stream: {n_nodes} nodes, {n_t} tiles in {n_groups} groups, proj_lat0 {lat0} "
            f"({timings['nodes']:.1f} s)")
        t0 = time.perf_counter()
        bs = np.array(batch_starts, dtype=np.int64)
        peaks["route"] = list(pool.map(_node_route, [(h, bnd, tile_group, bs, n_batches, o) for h in range(sz["H"])]))
        disk["after_route"] = _dir_bytes(work)
        shutil.rmtree(work / "nodes", ignore_errors=True)
        timings["route"] = time.perf_counter() - t0
        # ---- 3 edges + urban
        t0 = time.perf_counter()
        peaks["edges"] = list(pool.map(_edge_route, [(b, sz["H"], bnd, tile_group, part_lo, domains, sz["C"], o,
                                                      int(ebase[b])) for b in range(n_batches)]))
        disk["after_edges"] = _dir_bytes(work)
        shutil.rmtree(work / "map", ignore_errors=True)
        shutil.rmtree(work / "route", ignore_errors=True)
        # per tile group, the row batches that have records for it (only those spill files are opened)
        touched = [(r["bi"], r.pop("groups")) for r in peaks["edges"]]
        pb = np.concatenate([np.full(len(gs), b, np.int64) for b, gs in touched] + [np.zeros(0, np.int64)])
        pg = np.concatenate([gs.astype(np.int64) for _, gs in touched] + [np.zeros(0, np.int64)])
        del touched
        ob = np.lexsort((pb, pg))
        pb, pg = pb[ob], pg[ob]
        g_at = np.searchsorted(pg, np.arange(n_groups + 1), side="left")

        def src(g):
            k = int(part_of[g])
            return k, int(part_lo[k]), pb[g_at[g]:g_at[g + 1]]
        peaks["urban"] = list(pool.map(_urban_reduce, [(c, n_batches, o) for c in range(sz["C"])]))
        urban = _urban_table(work, sz["C"], domains, o, log)
        shutil.rmtree(work / "urb", ignore_errors=True)
        timings["edges"] = time.perf_counter() - t0
        main_mb["edges"] = _main_mb()
        # ---- 4 index, 5 tiles
        t0 = time.perf_counter()
        peaks["index"] = list(pool.map(_tile_index, [(g, tile_group, src(g), sz["H"], o) for g in range(n_groups)]))
        timings["index"] = time.perf_counter() - t0
        t0 = time.perf_counter()
        data_version = data_version or f"opennav-tiles+s{SCHEMA_VERSION}"
        ctx = {"out_dir": str(out_dir), "data_version": data_version, "bnd": [int(b) for b in bnd],
               "traffic": traffic, "n_domains": o.n_domains, "urban": urban, "urban_radius_m": o.urban_radius_m,
               "urban_gamma": o.urban_gamma, "tile_lat0": national}
        # in group order, a few jobs ahead of the workers; once the last group of a partition is written,
        # nothing reads that partition again: delete it (peak disk is then about max(spills, package), not the sum)
        res, futs = [], deque()
        disk["peak_in_tiles"] = 0

        def collect():
            r = futs.popleft().result()
            res.append(r)
            g = r["g"]
            k = int(part_of[g])
            if g == int(part_lo[k + 1]) - 1:
                disk["peak_in_tiles"] = max(disk["peak_in_tiles"], _dir_bytes(work) + _dir_bytes(out_dir / "tiles"))
                shutil.rmtree(work / "edges" / f"p{k:03d}", ignore_errors=True)
        for g in range(n_groups):
            futs.append(pool.submit(_tile_write, (g, tile_group, src(g), sz["H"], o, ctx)))
            while len(futs) >= 2 * workers + 2:
                collect()
        while futs:
            collect()
        peaks["tiles"] = res
        disk["work_at_end"] = _dir_bytes(work)
        main_mb["tiles"] = _main_mb()
        timings["tiles"] = time.perf_counter() - t0
    finally:
        pool.shutdown()
    tiles_meta = sorted((m for r in res for m in r["metas"]), key=lambda m: m["id"])
    head = map_stats
    n_rule_edges = sum(s["n_rule_edges"] for s in head)
    n_x = sum(s["x_edges"] for s in head)
    n_bv = sum(s["n_bans_vehicle"] for s in head)
    arcs = sum(r["arcs"] for r in res)
    cross = sum(r["cross"] for r in res)
    bans = sum(r["bans"] for r in res)
    body = {
        "format": "opennav-tiles", "schema_version": SCHEMA_VERSION, "data_version": data_version,
        "profile": profile_key, **profile_fields(profile_key),
        "boundaries": [f"{int(b):016x}" for b in bnd], "proj_lat0": lat0,
        "traffic_geo_params": {k: getattr(params, k) for k in TRAFFIC_GEO_FIELDS},
        "totals": {"nodes": n_nodes, "edges": n_edges, "arcs": arcs, "ghost_arcs": cross, "bans": bans, "tiles": n_t,
                   "x_edges": n_x, "edges_with_vehicle_rules": n_rule_edges, "bans_with_vehicle_condition": n_bv},
        "vehicle_metadata": "present" if (n_rule_edges or n_x or n_bv) else "absent-or-none-found",
        "known_behaviours": _profile_text(profile_key)[0], "limitations": _profile_text(profile_key)[1],
        "build_host": {"python": platform.python_version(), "system": platform.system()},
        "tiles": tiles_meta,
    }
    if order != "canonical" or traffic != "global" or national:
        body["builder"] = {"name": BUILDER, "preset": NATIONAL if national else None, "order": order,
                           "traffic": traffic}
        if traffic == "anchored":
            body["traffic_domains"] = [{**di, **({k: urban[di["domain"]][k] for k in ("top", "core", "cells")}
                                                 if urban.get(di["domain"]) else {})}
                                       for di in dom_info[1:]]
            body["traffic_outside_anchors"] = "none (urban = 0: traffic factor 1.0, free-flow times)"
    body["manifest_hash"] = manifest_hash(body)
    tmp = out_dir / (MANIFEST + ".tmp")
    tmp.write_text(json.dumps(body, indent=1, sort_keys=True))
    os.replace(tmp, out_dir / MANIFEST)
    if snap_order:  # bound to the manifest hash, so written after it (and its index last, as write_snap_order)
        write_order_index(out_dir, body["manifest_hash"], data_version, n_edges,
                          sorted((m for r in res for m in r["orders"]), key=lambda m: m["id"]))
    if not keep_work:
        shutil.rmtree(work, ignore_errors=True)
    timings["total"] = time.perf_counter() - t_start
    log(f"tiles: {n_t} tiles, {n_edges} edges, {cross} ghost arcs, {sum(m['bytes'] for m in tiles_meta)} bytes "
        f"(streaming, {workers} workers, budget {memory_mb} MB, {timings['total']:.1f} s)")
    result = dict(body)
    worker_peak = {k: max([r["peak_mb"] or 0 for r in v] or [0]) for k, v in peaks.items()}
    result["build_stats"] = {"timings_s": {k: round(v, 2) for k, v in timings.items()}, "sizes": sz,
                             "workers": workers, "batches": n_batches, "groups": n_groups,
                             "worker_peak_mb_after_stage": worker_peak, "main_peak_mb": _peak_mb(),
                             "main_mb_after_stage": main_mb,
                             "work_dir_bytes": disk, "package_bytes": sum(m["bytes"] for m in tiles_meta)}
    return result
