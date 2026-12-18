"""Checked, spatially packed snap blocks. Only the tile directory and nearby blocks are read.

Two formats, told apart by the sidecar's `index.json` key:

* **v2** (`snap_blocks_v2`, written by `prepare_pages` since WP3). Per tile: binary blocks, then a binary
  directory. A block holds about 128 directed edges grouped by polyline: each piece's polyline is stored
  once, with the directed edges that use it (edge key, tile-local index, class, flags, and whether the edge
  runs the stored polyline backwards). Grouping requires the same piece key, the same `length_m` bits and
  the same points, bit for bit (forwards or backwards); anything else gets its own group. Nothing densified
  is stored: `native/src/snap.rs` rebuilds the oracle's vertices on the fly, bit-identical to
  `snap.densify`, and runs the whole oracle snap (`snap.snap_oracle`) in one call that releases the GIL.
  The directory lists each block's bounds, offset, size and SHA-256; the index holds the directory's.

      block:     b"ONSNAPB2" | tile u32 | groups u32 | edges u32 | points u32 | 0 u64
                 points f64[points][2] | piece_key u64[groups] | length_m f64[groups] | edge_key u64[edges]
                 group_points u32[groups+1] | group_edges u32[groups+1] | local u32[edges] | flags i32[edges]
                 cls i8[edges] | reversed u8[edges]                                   (little-endian)
      directory: b"ONSNAPD2" | tile u32 | blocks u32 | 0 u64
                 per block: bounds f64[4] (lat min, lat max, lon min, lon max) | offset u64 | size u64 |
                 sha256[32]

* **v1** (`snap_blocks_v1`, earlier sidecars): `encode_tile` blocks with the densified vertices stored.
  Still read, by `SnapPages` (Python). A reader that predates v2 finds no `snap_blocks_v1` in a v2 index and
  snaps from the tiles instead (correct, slower), so neither side misreads the other.

Both readers keep an LRU of checked blocks, capped at `SNAP_CACHE_MAX_BYTES`.
"""
from __future__ import annotations

import ctypes as ct
import os
import struct
import threading
import weakref
from collections import OrderedDict
from pathlib import Path

import numpy as np

from . import fileio
from .fileio import BoundedReader, drop_enabled
from .format import decode_tile, encode_tile
from .keys import SnapError, TileIntegrityError, TileMismatchError, sha256_bytes

BLOCK_EDGES = 128
SNAP_CACHE_MAX_BYTES = 8_000_000  # WP3: the snap LRU never needs more (v2 blocks are a few KB)
INDEX_KEY = 'snap_blocks_v2'
INDEX_KEY_V1 = 'snap_blocks_v1'
BLOCK_MAGIC = b'ONSNAPB2'
DIR_MAGIC = b'ONSNAPD2'
_BLOCK_HEADER = struct.Struct('<8sIIIIQ')
_DIR_HEADER = struct.Struct('<8sIIQ')
_DIR_ENTRY = struct.Struct('<4dQQ32s')


# ----------------------------------------------------------------------------- v2 writer
def _ranges(starts, counts):
    """Concatenated `range(s, s + c)` for each (s, c), vectorised."""
    counts = np.asarray(counts, dtype=np.int64)
    total = int(counts.sum())
    if not total:
        return np.zeros(0, dtype=np.int64)
    first = np.cumsum(counts) - counts
    return np.repeat(np.asarray(starts, dtype=np.int64) - first, counts) + np.arange(total)


def _geometry_groups(tile):
    """Directed edges grouped by polyline. Returns `(base, members, member_off, reversed)`: group g's polyline
    is edge `base[g]`'s; its edges are `members[member_off[g]:member_off[g + 1]]` (local order), `reversed`
    per member. A member joins a group only with the same piece key, the same `length_m` bits and the same
    points, bit for bit, forwards or backwards."""
    c = tile.c
    n = tile.n_edges
    off = c['geom_off'].astype(np.int64)
    npts = np.diff(off)
    if n and npts.min() < 2:
        raise TileIntegrityError(f'tile {tile.id}: an edge has fewer than 2 points')
    pk = c['piece_key']
    lbits = np.ascontiguousarray(c['length_m'], dtype='<f8').view('<u8')
    gbits = np.ascontiguousarray(c['geom'], dtype='<f8').view('<u8')  # (P, 2)
    order = np.lexsort((np.arange(n), pk)).astype(np.int64)
    keys = pk[order]
    cuts = np.flatnonzero(np.r_[True, keys[1:] != keys[:-1], True]) if n else np.zeros(1, dtype=np.int64)
    run_start, run_len = cuts[:-1], np.diff(cuts)
    group_of = np.full(n, -1, dtype=np.int64)  # by position in `order`
    rev = np.zeros(n, dtype=np.uint8)
    # runs of two (the two directions of a two-way piece): pair them when the polylines match
    two = run_start[run_len == 2]
    a, b = order[two], order[two + 1]
    same_len = (npts[a] == npts[b]) & (lbits[a] == lbits[b])
    paired = np.zeros(len(two), dtype=bool)
    for backwards in (1, 0):
        cand = np.flatnonzero(same_len & ~paired)
        if not len(cand):
            continue
        cnt = npts[a[cand]]
        ia = _ranges(off[a[cand]], cnt)
        pos = ia - np.repeat(off[a[cand]], cnt)
        ib = np.repeat(off[b[cand]], cnt) + (np.repeat(cnt, cnt) - 1 - pos if backwards else pos)
        bad = np.any(gbits[ia] != gbits[ib], axis=1)
        ok = np.bincount(np.repeat(np.arange(len(cand)), cnt), weights=bad, minlength=len(cand)) == 0
        hit = cand[ok]
        paired[hit] = True
        rev[two[hit] + 1] = backwards
    # group numbering in `order` position order: a paired second edge joins the group of the first
    starts_group = np.ones(n, dtype=bool)
    starts_group[two[paired] + 1] = False
    # longer runs (rare): pairwise checks in Python
    for s0, ln in zip(run_start[run_len > 2].tolist(), run_len[run_len > 2].tolist()):
        bases = []
        for pos_ in range(s0, s0 + ln):
            e = int(order[pos_])
            line = gbits[off[e]:off[e + 1]]
            for base_pos in bases:
                f = int(order[base_pos])
                if npts[f] == npts[e] and lbits[f] == lbits[e]:
                    other = gbits[off[f]:off[f + 1]]
                    if np.array_equal(other, line):
                        starts_group[pos_], rev[pos_] = False, 0
                        group_of[pos_] = base_pos
                        break
                    if np.array_equal(other[::-1], line):
                        starts_group[pos_], rev[pos_] = False, 1
                        group_of[pos_] = base_pos
                        break
            else:
                bases.append(pos_)
    gid = np.cumsum(starts_group) - 1
    # members not at their group's first position (long runs) take the group of their base position
    late = group_of >= 0
    gid[late] = gid[group_of[late]]
    member_order = np.argsort(gid, kind='stable')
    members = order[member_order]
    member_rev = rev[member_order]
    counts = np.bincount(gid, minlength=int(gid.max()) + 1 if n else 0)
    member_off = np.r_[0, np.cumsum(counts)]
    base = members[member_off[:-1]]
    return base, members, member_off, member_rev


def _str_blocks(boxes, sizes):
    """Sort-tile-recursive packing of groups by box centre, about BLOCK_EDGES directed edges per block."""
    strips = max(1, int(np.ceil(np.sqrt(sizes.sum() / BLOCK_EDGES))))
    by_lat = np.argsort(boxes[:, 0] + boxes[:, 1], kind='stable')
    for strip in np.array_split(by_lat, strips):
        ordered = strip[np.argsort(boxes[strip, 2] + boxes[strip, 3], kind='stable')]
        total = np.cumsum(sizes[ordered])
        start = 0
        while start < len(ordered):  # greedy: up to BLOCK_EDGES edges (at least one group) per block
            stop = max(start + 1, int(np.searchsorted(total, (total[start - 1] if start else 0) + BLOCK_EDGES,
                                                          side='right')))
            yield ordered[start:stop]
            start = stop


def snap_page_parts(tile):
    """Encode one tile's v2 snap blocks without writing them: `(bounds, blocks)`, blocks = [(bytes, sha256)]."""
    if not tile.n_edges:
        return [], []
    c = tile.c
    base, members, member_off, member_rev = _geometry_groups(tile)
    off = c['geom_off'].astype(np.int64)
    geom = np.ascontiguousarray(c['geom'], dtype='<f8')
    boxes = tile.bbox()[base]  # a group's box is its base edge's (same points)
    sizes = np.diff(member_off)
    npts = off[base + 1] - off[base]
    piece = c['piece_key'][base].astype('<u8')
    length = c['length_m'][base].astype('<f8')
    edge_key, flags, cls = c['edge_key'].astype('<u8'), c['flags'].astype('<i4'), c['cls'].astype('i1')
    bounds, blocks = [], []
    for sel in _str_blocks(boxes, sizes):
        m = members[_ranges(member_off[sel], sizes[sel])]
        mrev = member_rev[_ranges(member_off[sel], sizes[sel])]
        data = b''.join([
            _BLOCK_HEADER.pack(BLOCK_MAGIC, tile.id, len(sel), len(m), int(npts[sel].sum()), 0),
            geom[_ranges(off[base[sel]], npts[sel])].tobytes(),
            piece[sel].tobytes(),
            length[sel].tobytes(),
            edge_key[m].tobytes(),
            np.r_[0, np.cumsum(npts[sel])].astype('<u4').tobytes(),
            np.r_[0, np.cumsum(sizes[sel])].astype('<u4').tobytes(),
            m.astype('<u4').tobytes(),
            flags[m].tobytes(),
            cls[m].tobytes(),
            mrev.astype('u1').tobytes(),
        ])
        b = boxes[sel]
        bounds.append([b[:, 0].min(), b[:, 1].max(), b[:, 2].min(), b[:, 3].max()])
        blocks.append((data, sha256_bytes(data)))
    return bounds, blocks


def write_snap_parts(tile_id, bounds, blocks, stream):
    """Write encoded v2 blocks at the stream's position, then their directory; return its index entry."""
    entries = []
    for box, (data, digest) in zip(bounds, blocks):
        entries.append(_DIR_ENTRY.pack(*map(float, box), stream.tell(), len(data), bytes.fromhex(digest)))
        stream.write(data)
    directory = _DIR_HEADER.pack(DIR_MAGIC, tile_id, len(entries), 0) + b''.join(entries)
    entry = [stream.tell(), len(directory), sha256_bytes(directory)]
    stream.write(directory)
    return entry


def write_snap_pages(tile, stream):
    return write_snap_parts(tile.id, *snap_page_parts(tile), stream)


# ----------------------------------------------------------------------------- v1 (read; written only by tests)
def _blocks_v1(tile):
    boxes = tile.bbox()
    strips = max(1, int(np.ceil(np.sqrt(len(boxes) / BLOCK_EDGES))))
    by_lat = np.argsort(boxes[:, 0] + boxes[:, 1], kind='stable')
    for strip in np.array_split(by_lat, strips):
        indices = strip[np.argsort(boxes[strip, 2] + boxes[strip, 3], kind='stable')]
        for start in range(0, len(indices), BLOCK_EDGES):
            yield indices[start:start + BLOCK_EDGES]


def snap_page_parts_v1(tile):
    """The v1 encoder (densified vertices stored), kept so tests can check that v1 sidecars still read."""
    from .snap import densify

    bounds, blocks = [], []
    for indices in _blocks_v1(tile):
        boxes = tile.bbox()[indices]
        bounds.append([boxes[:, 0].min(), boxes[:, 1].max(), boxes[:, 2].min(), boxes[:, 3].max()])
        geometry = [tile.edge_geom(edge) for edge in indices]
        vertices = [densify(line, float(length)) for line, length in zip(geometry, tile.c['length_m'][indices])]
        columns = {name: tile.c[name][indices] for name in ('edge_key', 'piece_key', 'cls', 'flags')}
        columns.update(local=indices.astype(np.uint32), boxes=boxes, geom=np.concatenate(geometry),
                       geom_off=np.cumsum([0, *map(len, geometry)], dtype=np.uint32),
                       vertices=np.concatenate(vertices),
                       rows=np.repeat(np.arange(len(indices), dtype=np.uint16), list(map(len, vertices))))
        data = encode_tile({'tile_id': tile.id}, columns)
        blocks.append((data, sha256_bytes(data)))
    return bounds, blocks


def write_snap_parts_v1(tile_id, bounds, blocks, stream):
    locations, hashes = [], []
    for data, digest in blocks:
        locations.append((stream.tell(), len(data)))
        hashes.append(bytes.fromhex(digest))
        stream.write(data)
    directory = encode_tile({'tile_id': tile_id}, dict(
        bounds=np.asarray(bounds, dtype=np.float64).reshape(-1, 4),
        locations=np.asarray(locations, dtype=np.uint64).reshape(-1, 2),
        hashes=np.frombuffer(b''.join(hashes), dtype=np.uint8).reshape(-1, 32)))
    entry = [stream.tell(), len(directory), sha256_bytes(directory)]
    stream.write(directory)
    return entry


class SnapPages:
    """v1 reader. One LRU for directories and blocks. All views share one charged bytes buffer per entry."""

    native = False

    def __init__(self, directory, entries, count, budget):
        self.path = Path(directory) / 'snap.bin'
        self.entries = entries
        self.budget = budget
        self.cache = OrderedDict()
        self.resident = self.hits = self.evictions = self.reads = self.bytes_read = 0
        self._stream = None
        self._finalizer = None
        try:
            if len(entries) != count or self.path.stat().st_size != sum(entries[-1][:2]):
                raise TileIntegrityError('incorrect snap page count or size')
        except (OSError, IndexError, TypeError) as error:
            raise TileIntegrityError('cannot open snap pages') from error

    def _get_stream(self):
        if self._stream is None or self._stream.closed:
            stream = BoundedReader(self.path)
            self._stream = stream
            self._finalizer = weakref.finalize(self, stream.close)
        return self._stream

    def close(self):
        if self._finalizer is not None:
            self._finalizer()
            self._finalizer = None
        self._stream = None

    def _load(self, stream, owner, entry):
        offset, size, digest = entry
        if offset in self.cache:
            self.hits += 1
            self.cache.move_to_end(offset)
            return self.cache[offset][1]
        stream.seek(offset)
        data = stream.read(size)
        if len(data) != size or sha256_bytes(data) != digest:
            raise TileIntegrityError(f'snap page for tile {owner}: SHA-256 mismatch')
        header, columns = decode_tile(data)
        if header['tile_id'] != owner:
            raise TileIntegrityError('incorrect snap page owner')
        self.reads += 1
        self.bytes_read += size
        if size <= self.budget:
            while self.resident + size > self.budget:
                _, (removed, _) = self.cache.popitem(last=False)
                self.resident -= removed
                self.evictions += 1
            self.cache[offset] = size, columns
            self.resident += size
        return columns

    def batches(self, order, tile_distances, query, scale, radius, cutoff):
        """Visit whole blocks nearest first, retaining all vertices at the global cutoff."""
        from .snap import box_distances

        stream = self._get_stream()
        for owner in order:
            if tile_distances[owner] > cutoff():
                break
            directory = self._load(stream, owner, self.entries[owner])
            distances = box_distances(directory['bounds'], query, scale)
            for block in np.argsort(distances, kind='stable'):
                if distances[block] > min(radius, cutoff()):
                    break
                offset, size = map(int, directory['locations'][block])
                digest = directory['hashes'][block].tobytes().hex()
                columns = self._load(stream, owner, (offset, size, digest))
                vertices = columns['vertices']
                rows = columns['rows']
                eligible = box_distances(columns['boxes'], query, scale) <= radius
                delta = vertices * scale - query
                values = np.sqrt(delta[:, 0] ** 2 + delta[:, 1] ** 2)
                keep = eligible[rows] & (values <= cutoff())
                if keep.any():
                    yield owner, values[keep], rows[keep], columns


# ----------------------------------------------------------------------------- v2 reader (native)
_OK, _NEED_RANKS, _NO_ROAD, _BUFFER = 0, 1, -1, -5


class _DirRef(ct.Structure):
    _fields_ = [('offset', ct.c_uint64), ('size', ct.c_uint64), ('digest', ct.c_uint8 * 32)]


class _Query(ct.Structure):
    _fields_ = [('lat', ct.c_double), ('lon', ct.c_double), ('k0', ct.c_double), ('k1', ct.c_double),
                ('r_max', ct.c_double), ('allow_highway', ct.c_int32), ('ordered', ct.c_int32),
                ('trunk', ct.c_int32), ('link', ct.c_int32)]


class _Answer(ct.Structure):
    _fields_ = [('lat', ct.c_double), ('lon', ct.c_double), ('dist_m', ct.c_double), ('piece_key', ct.c_uint64),
                ('n_edges', ct.c_uint32), ('tie', ct.c_uint32), ('n_owners', ct.c_uint32), ('n_extra', ct.c_uint32)]


_EDGE = np.dtype([('tile', '<u4'), ('local', '<u4'), ('key', '<u8'), ('frac', '<f8')])
_LIBRARIES: dict = {}


def snap_library(path):
    """The snap entry points of the tiled library, loaded with `ctypes.CDLL` (calls release the GIL), and
    the numpy arithmetic mode the self-check found. Cached per path."""
    path = str(Path(path).resolve())
    hit = _LIBRARIES.get(path)
    if hit is not None:
        return hit
    lib = ct.CDLL(path)
    if not hasattr(lib, 'opennav_snap_v2_open'):
        raise TileMismatchError(f'{path}: the tiled library predates snap.bin v2; rebuild it (native/tiles.md)')
    p, u64, i32, sz, dbl = ct.c_void_p, ct.c_uint64, ct.c_int32, ct.c_size_t, ct.c_double
    lib.opennav_snap_v2_open.argtypes = [p, sz, sz, p, p, u64, i32, i32, ct.POINTER(p)]
    lib.opennav_snap_v2_query.argtypes = [p, ct.POINTER(_Query), ct.POINTER(_Answer), p, sz]
    lib.opennav_snap_v2_owners.argtypes = [p, p, sz]
    lib.opennav_snap_v2_resolve.argtypes = [p, p, sz, ct.POINTER(_Answer), p, sz]
    lib.opennav_snap_v2_edges.argtypes = [p, p, sz]
    lib.opennav_snap_v2_error.argtypes = [p, p, sz]
    lib.opennav_snap_v2_error.restype = sz
    lib.opennav_snap_v2_stats.argtypes = [p, p]
    lib.opennav_snap_v2_free.argtypes = [p]
    if hasattr(lib, 'opennav_snap_v2_open_shared'):
        lib.opennav_snap_v2_open_shared.argtypes = [p, ct.POINTER(p)]
        lib.opennav_snap_v2_open_shared.restype = ct.c_int32
    lib.opennav_snap_v2_free.restype = None
    lib.opennav_snap_v2_densify.argtypes = [p, sz, dbl, i32, p, sz, ct.POINTER(sz)]
    lib.opennav_snap_v2_project.argtypes = [p, sz, dbl, dbl, dbl, dbl, p, p]
    lib.opennav_snap_v2_box_distance.argtypes = [p, dbl, dbl, dbl, dbl]
    lib.opennav_snap_v2_box_distance.restype = dbl
    lib.opennav_snap_v2_sha256.argtypes = [p, sz, p]
    lib.opennav_snap_v2_sha256.restype = None
    for name in ('open', 'query', 'owners', 'resolve', 'edges', 'stats', 'densify', 'project'):
        getattr(lib, f'opennav_snap_v2_{name}').restype = ct.c_int32
    fma = _self_check(lib)
    _LIBRARIES[path] = lib, fma
    return lib, fma


def native_densify(lib, geo, length_m, fma):
    geo = np.ascontiguousarray(geo, dtype=np.float64)
    cap = max(len(geo), int(length_m // 25) + 2 if np.isfinite(length_m) else 0) + 2
    out = np.empty((cap, 2))
    n = ct.c_size_t()
    status = lib.opennav_snap_v2_densify(geo.ctypes.data, len(geo), float(length_m), int(fma), out.ctypes.data,
                                         cap, ct.byref(n))
    if status:
        raise ValueError(f'native densify failed ({status})')
    return out[:n.value]


def native_project(lib, geo, q, k, at=None):
    geo = np.ascontiguousarray(geo, dtype=np.float64)
    out = np.empty(4)
    pt = None if at is None else np.ascontiguousarray(at, dtype=np.float64)
    status = lib.opennav_snap_v2_project(geo.ctypes.data, len(geo), float(q[0]), float(q[1]), float(k[0]),
                                         float(k[1]), None if pt is None else pt.ctypes.data, out.ctypes.data)
    if status:
        raise ValueError(f'native project failed ({status})')
    return float(out[0]), float(out[1]), out[2:4].copy()


def self_check_cases(seed=20261217, n=400):
    """Deterministic polylines for the arithmetic self-check: straight, curved, sparse (densified), with
    repeated and all-equal points, 2-point edges, and lengths at the densify threshold."""
    rng = np.random.default_rng(seed)
    cases = []
    for i in range(n):
        m = int(rng.integers(2, 14))
        steps = rng.normal(size=(m, 2)) * 10 ** rng.uniform(-6, -2.5)
        if i % 3 == 0:  # curved: rotating heading
            ang = np.cumsum(rng.uniform(-0.6, 0.6, size=m))
            steps = np.c_[np.cos(ang), np.sin(ang)] * 10 ** rng.uniform(-5, -3)
        geo = np.cumsum(steps, axis=0) + [rng.uniform(25, 49), rng.uniform(-124, -67)]
        if i % 7 == 1 and m > 2:
            j = int(rng.integers(1, m))
            geo[j] = geo[j - 1]
        if i % 29 == 3:
            geo[:] = geo[0]
        if i % 5 == 0:
            length = 50.0 * (m - 1) + float(rng.choice([0.0, 1e-9, -1e-9]))
        else:
            length = float(rng.uniform(0, 3000) if i % 2 else rng.uniform(0, 300))
        cases.append((geo, length))
    return cases


def _self_check(lib):
    """Prove on this platform that the native arithmetic is numpy's: densify (choosing whether numpy's
    `interp` contracts to FMA), `_project` (both paths, with and without `at`) and `box_distances`. Fails
    closed: no snapping through a library that differs from the Python reference in one bit."""
    from .router import _project
    from .snap import box_distances, densify

    cases = self_check_cases()
    want = [densify(geo, length) for geo, length in cases]
    fma = None
    for mode in (0, 1):
        if all(np.array_equal(w.view(np.uint64), native_densify(lib, g, L, mode).view(np.uint64))
               for (g, L), w in zip(cases, want)):
            fma = mode
            break
    if fma is None:
        raise TileMismatchError('native snapping is not bit-identical to numpy here (densify); use the Python '
                                'snap blocks (v1) or the tiles')
    rng = np.random.default_rng(7)
    for geo, _ in cases[:200]:
        k = (110540.0, 111320.0 * np.cos(np.radians(float(rng.uniform(25, 49)))))
        q = np.array([geo[0, 0] * k[0] + rng.normal() * 30, geo[0, 1] * k[1] + rng.normal() * 30])
        for at in (None, q + rng.normal(size=2)):
            d, frac, p = _project(geo, q, k, at=at)
            nd, nfrac, np_ = native_project(lib, geo, q, k, at)
            if (np.float64(d).tobytes(), np.float64(frac).tobytes(), np.asarray(p, dtype=np.float64).tobytes()) != \
                    (np.float64(nd).tobytes(), np.float64(nfrac).tobytes(), np_.tobytes()):
                raise TileMismatchError('native snapping is not bit-identical to numpy here (_project)')
        box = np.array([[geo[:, 0].min(), geo[:, 0].max(), geo[:, 1].min(), geo[:, 1].max()]])
        bd = float(box_distances(box, q, k)[0])
        nb = lib.opennav_snap_v2_box_distance(box.ctypes.data, float(q[0]), float(q[1]), float(k[0]), float(k[1]))
        if np.float64(bd).tobytes() != np.float64(nb).tobytes():
            raise TileMismatchError('native snapping is not bit-identical to numpy here (box distance)')
    return fma


class NativeSnapPages:
    """v2 reader: the snap oracle in Rust over `snap.bin` v2, with its own checked LRU (`budget` bytes).

    `share`: another `NativeSnapPages` on the same sidecar whose LRU, file handle and block directory this one
    uses (thread routers on one page cache, review 2 WP-C): one budget and one copy of each block for all of
    them; only the per-snap scratch and the read counters are this reader's own (`owner` is then `share`'s)."""

    native = True

    def __init__(self, directory, entries, store, budget, library, share=None):
        self.path = Path(directory) / 'snap.bin'
        self.entries = entries
        self.budget = int(budget) if share is None else share.budget
        self.owner = share.owner if share is not None else self
        self._handle, self._finalizer = None, None
        self._flushed = (0, 0, 0)
        if share is not None:
            self._lib, self.fma = share._lib, share.fma
            if not hasattr(self._lib, 'opennav_snap_v2_open_shared') or share._handle is None:
                raise TileMismatchError('the tiled library cannot share a snap LRU; rebuild it (native/tiles.md)')
            self._extents = share._extents
            handle = ct.c_void_p()
            if self._lib.opennav_snap_v2_open_shared(share._handle, ct.byref(handle)):
                raise TileIntegrityError('cannot share the snap pages')
            self._init_handle(handle)
            return
        try:
            if len(entries) != store.n_tiles or self.path.stat().st_size != sum(entries[-1][:2]):
                raise TileIntegrityError('incorrect snap page count or size')
            refs = (_DirRef * len(entries))()
            for ref, (offset, size, digest) in zip(refs, entries):
                ref.offset, ref.size = int(offset), int(size)
                ct.memmove(ref.digest, bytes.fromhex(digest), 32)
        except (OSError, IndexError, TypeError, ValueError) as error:
            raise TileIntegrityError('cannot open snap pages') from error
        self._lib, self.fma = snap_library(library)
        self._extents = np.ascontiguousarray(store.extents, dtype=np.float64)
        raw = os.fsencode(self.path)
        handle = ct.c_void_p()
        status = self._lib.opennav_snap_v2_open(raw, len(raw), len(entries), refs, self._extents.ctypes.data,
                                                self.budget, int(self.fma), int(drop_enabled()), ct.byref(handle))
        if status:
            raise TileIntegrityError(f'cannot open snap pages ({status})')
        self._init_handle(handle)

    def _init_handle(self, handle):
        self._handle = handle
        self._finalizer = weakref.finalize(self, self._lib.opennav_snap_v2_free, handle)
        self._answer = _Answer()
        self._query = _Query()
        self._edges = np.zeros(8, dtype=_EDGE)
        self._owners = np.zeros((256, 2), dtype=np.uint32)
        # One snap at a time per reader: a snap is up to four calls (query, owners, resolve, edges) sharing
        # the handle's pending state and these buffers. The GIL is released inside each call.
        self._lock = threading.Lock()

    def close(self):
        if self._finalizer is not None:
            self._finalizer()
            self._finalizer = None
            self._handle = None

    # -- counters (the v1 reader's names)
    def stats(self) -> dict:
        out = np.zeros(8, dtype=np.uint64)
        if self._handle is not None:
            self._lib.opennav_snap_v2_stats(self._handle, out.ctypes.data)
        names = ('resident', 'hits', 'reads', 'bytes_read', 'evictions', 'entries', 'budget', 'page_drops')
        return {name: int(v) for name, v in zip(names, out)}

    resident = property(lambda self: self.stats()['resident'])
    hits = property(lambda self: self.stats()['hits'])
    reads = property(lambda self: self.stats()['reads'])
    bytes_read = property(lambda self: self.stats()['bytes_read'])
    evictions = property(lambda self: self.stats()['evictions'])
    cached = property(lambda self: self.stats()['entries'])

    def _fail(self, status):
        size = 512
        buf = ct.create_string_buffer(size)
        n = self._lib.opennav_snap_v2_error(self._handle, buf, size)
        message = buf.raw[:min(n, size)].decode('utf-8', 'replace') or f'native snap failed (status {status})'
        raise TileIntegrityError(message)

    def _ranks(self, order, count):
        if len(self._owners) < count:
            self._owners = np.zeros((count, 2), dtype=np.uint32)
        if self._lib.opennav_snap_v2_owners(self._handle, self._owners.ctypes.data, len(self._owners)):
            raise TileIntegrityError('native snap: cannot read the candidate owners')
        owners = self._owners[:count]
        ranks = np.empty(count, dtype=np.uint32)
        for tile in np.unique(owners[:, 0]).tolist():
            sel = owners[:, 0] == tile
            ranks[sel] = order.ranks(tile)[owners[sel, 1]]
        return ranks

    def snap(self, router, lat: float, lon: float, allow_highway: bool = False):
        with self._lock:
            try:
                return self._snap(router, lat, lon, allow_highway)
            finally:
                self._flush_io()

    def _flush_io(self):
        """Count this reader's snap.bin reads (made in Rust) in `fileio`'s logical read counters, as the v1
        reader's `BoundedReader` reads are counted."""
        s = self.stats()
        now = (s['reads'], s['bytes_read'], s['page_drops'])
        reads, nbytes, drops = (a - b for a, b in zip(now, self._flushed))
        if reads or drops:
            fileio.count_reads('snap.bin', reads, nbytes, drops)
            self._flushed = now

    def _snap(self, router, lat, lon, allow_highway):
        from ..engine.graph import F_LINK, TRUNK
        from .router import EdgeRef, TileSnap

        k = router.snap_k(lat, lon)
        q, a = self._query, self._answer
        q.lat, q.lon, q.k0, q.k1, q.r_max = float(lat), float(lon), float(k[0]), float(k[1]), float(router.r_max_m)
        q.allow_highway, q.ordered, q.trunk, q.link = bool(allow_highway), router.snap_order is not None, TRUNK, F_LINK
        lib, handle = self._lib, self._handle
        status = lib.opennav_snap_v2_query(handle, ct.byref(q), ct.byref(a), self._edges.ctypes.data, len(self._edges))
        if status == _NEED_RANKS:
            count = a.n_owners + a.n_extra
            ranks = self._ranks(router.snap_order, count)
            status = lib.opennav_snap_v2_resolve(handle, ranks.ctypes.data, count, ct.byref(a),
                                                 self._edges.ctypes.data, len(self._edges))
        if status == _BUFFER:
            self._edges = np.zeros(max(2 * len(self._edges), a.n_edges), dtype=_EDGE)
            status = lib.opennav_snap_v2_edges(handle, self._edges.ctypes.data, len(self._edges))
        if status == _NO_ROAD:
            raise SnapError(f"no drivable road within {router.r_max_m:g} m of {lat},{lon}")
        if status != _OK:
            self._fail(status)
        rows = self._edges[:a.n_edges].tolist()
        return TileSnap(lat=a.lat, lon=a.lon, dist_m=a.dist_m, tie=bool(a.tie), piece_key=int(a.piece_key),
                        edges=[(EdgeRef(t, local, key), frac) for t, local, key, frac in rows])


def open_snap_pages(router, directory, budget, share=None):
    """The snap reader for a prepared sidecar (v2 native, else v1 Python), or None if it has no snap blocks.
    The LRU budget is capped at `SNAP_CACHE_MAX_BYTES`. `share`: a v2 reader on the same sidecar whose LRU the
    new reader uses (ignored for v1 readers, which keep their own)."""
    prepared = router.prepared
    budget = min(int(budget), SNAP_CACHE_MAX_BYTES)
    if getattr(prepared, 'snap_entries_v2', None) is not None:
        if not getattr(share, 'native', False) or not hasattr(share._lib, 'opennav_snap_v2_open_shared'):
            share = None  # a v1 reader, or a library without shared snap LRUs: this reader keeps its own
        return NativeSnapPages(directory, prepared.snap_entries_v2, router.store, budget, router.library._name,
                               share=share)
    if prepared.snap_entries is not None:
        return SnapPages(directory, prepared.snap_entries, router.store.n_tiles, budget)
    return None
