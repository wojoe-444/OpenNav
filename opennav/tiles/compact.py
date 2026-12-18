"""Compact native sidecar (format v2): the same search data as v1, read in smaller checked pieces.

A query reads whole pages only for its endpoint tiles (and the rare tile without a transit core), the search
cores of the tiles it sweeps, and the unpack data of the tiles its path crosses. v1 stores each of those as
one checked chunk; v2 keeps every value bit for bit and changes only how it is stored:

* Pages keep the search columns, with integer columns narrowed where the values fit (u16 with 0xFFFF for
  NONE32, u32 offsets). A tile without traffic (every `urban` is 0, so every edge time is exactly its free
  time) drops the four traffic columns; the query reweights it with zeros, which gives the same times bit for
  bit (`1 + cw * 0 * x == 1`). Edge keys and lengths, needed only for endpoints and path edges in the tile,
  move to checked detail blocks of `DETAIL_EDGES` edges in `details.bin`.
* Search cores of tiles without traffic drop `ca` and `cb` (all zero: the swept weight `c0 + a*0 + b*0` is
  `c0`), and the unused `orig_local`.
* Unpack data is flattened per core arc (root) into its transit edges in path order, and cut into blocks of
  consecutive roots of about `UNPACK_BLOCK_BYTES`. Each block carries its own edge and turn tables, so a path
  reads only the blocks of the arcs it uses. The block directory (first root, offset, size, SHA-256 per
  block) is part of the core chunk, which is itself checked against the index.

Format v3 (`FORMAT_V3`, review 2 WP-C) is v2 with the search cores in a binary layout (`encode_core_v3`):
a 32-byte header instead of JSON, u32 arc offsets, u16 node/tile/slot ids where every value fits, and the
unpack block directory as u32 offsets relative to the tile's blocks (so a core does not depend on where its
blocks land in transit.bin). Pages, detail blocks and unpack blocks are v2's, byte for byte. v3 cores are read
only by the native chunk store (`native/src/chunks.rs`); `upgrade_sidecar` makes a v3 sidecar from a v2 one.

Every piece is checked by SHA-256 before use, so a compact sidecar fails closed exactly like v1. See
native/tiles.md ("Compact sidecar").
"""
from __future__ import annotations

import ctypes as ct
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct

import numpy as np

from .fileio import BoundedReader
from .format import decode_tile, encode_tile, tile_layout
from .keys import NONE32, TileIntegrityError, TileMismatchError, sha256_bytes

FORMAT_V1 = 'native-car-pages-v1'
FORMAT_V2 = 'native-car-pages-v2'
FORMAT_V3 = 'native-car-pages-v3'
#: index.json key of the transit entries, by core format (1: v1 chunks; 2: v2 JSON cores; 3: v3 binary cores)
TRANSIT_KEYS = {1: 'transit_core_v1', 2: 'transit_core_v2', 3: 'transit_core_v3'}
DETAIL_EDGES = 1024
UNPACK_BLOCK_BYTES = 8192
U16_NONE = 0xFFFF
TRAFFIC_COLUMNS = ('cls', 'urban', 'inbound', 'dist_core_km')
_BLOCK_MAGIC = b'ONUB'


# ---------------------------------------------------------------------------------------------------------
# Narrow integer columns
# ---------------------------------------------------------------------------------------------------------

def narrow_u32(values):
    """u16 (NONE32 stored as 0xFFFF) when every other value is below 0xFFFF, else the u32 column."""
    values = np.asarray(values)
    if values.dtype != np.uint32:
        raise TileIntegrityError('expected a u32 column')
    real = values[values != NONE32]
    if len(real) and int(real.max()) >= U16_NONE:
        return values
    return np.where(values == NONE32, U16_NONE, values).astype(np.uint16)


def widen_u32(values):
    if values.dtype == np.uint32:
        return values
    if values.dtype != np.uint16:
        raise TileIntegrityError('invalid narrow column')
    out = values.astype(np.uint32)
    out[values == U16_NONE] = NONE32
    return out


def narrow_offsets(values):
    values = np.asarray(values)
    if values.dtype != np.int64:
        raise TileIntegrityError('expected an i64 offset column')
    if len(values) and (int(values.min()) < 0 or int(values.max()) > 0xFFFFFFFF):
        return values
    return values.astype(np.uint32)


def widen_offsets(values):
    if values.dtype == np.int64:
        return values
    if values.dtype != np.uint32:
        raise TileIntegrityError('invalid narrow offsets')
    return values.astype(np.int64)


# ---------------------------------------------------------------------------------------------------------
# Pages and detail blocks
# ---------------------------------------------------------------------------------------------------------

def compact_page(blob, owner, detail_base):
    """(v2 page blob, detail bytes) for one v1 page blob; the detail blocks start at `detail_base` in
    details.bin."""
    header, cols = decode_tile(blob)
    if header.get('tile_id') != owner:
        raise TileIntegrityError('incorrect native page owner')
    keys, lengths = cols['edge_key'], cols['length_m']
    if keys.dtype != np.dtype('<u8') or lengths.dtype != np.dtype('<f8'):
        raise TileIntegrityError('unexpected detail column types')
    edges = len(cols['free'])
    static = not bool(np.any(cols['urban']))
    out = {key: cols[key] for key in ('free', 'route', 'route_id', 'eta', 'eta_id')}
    out['arc_off'] = narrow_offsets(cols['arc_off'])
    for key in ('arc_out', 'dst_tile', 'dst_slot'):
        out[key] = narrow_u32(cols[key])
    if not static:
        out.update({key: cols[key] for key in TRAFFIC_COLUMNS})
    n_blocks = -(-edges // DETAIL_EDGES)
    parts = []
    offsets = [detail_base]
    shas = np.zeros((n_blocks, 32), dtype=np.uint8)
    for b in range(n_blocks):
        lo, hi = b * DETAIL_EDGES, min(edges, (b + 1) * DETAIL_EDGES)
        data = keys[lo:hi].tobytes() + lengths[lo:hi].tobytes()
        parts.append(data)
        offsets.append(offsets[-1] + len(data))
        shas[b] = np.frombuffer(hashlib.sha256(data).digest(), dtype=np.uint8)
    out['detail_off'] = np.asarray(offsets, dtype=np.uint64)
    out['detail_sha'] = shas
    page = encode_tile(dict(tile_id=owner, page_format=2, static=static, edges=edges), out)
    return page, b''.join(parts)


def detail_block(data, digest, owner, block, edges):
    """(edge keys, lengths) of a checked detail block."""
    lo = block * DETAIL_EDGES
    n = min(edges, lo + DETAIL_EDGES) - lo
    if n <= 0 or len(data) != 16 * n or hashlib.sha256(data).digest() != bytes(digest):
        raise TileIntegrityError(f'native page {owner}: detail block {block} does not match')
    return np.frombuffer(data, dtype='<u8', count=n), np.frombuffer(data, dtype='<f8', count=n, offset=8 * n)


def expand_page(page, read, owner):
    """The v1 search columns of a v2 page, for preparation (bounds, transit cores): narrowed columns widened,
    edge keys and lengths from its checked detail blocks (`read(offset, size)` reads details.bin), and the four
    traffic columns of a static page as zeros. Zeros give the same bound and transit-core bytes as the dropped
    values: every `urban` of a static page is 0, so each traffic factor is exactly 1 (`1 + 0 * x`) and every
    affine coefficient is a zero that a v2 core does not store (`compact_transit` drops `ca`/`cb` and the
    blocks' traffic columns when they are all zero)."""
    header, cols = decode_tile(page)
    if header.get('tile_id') != owner or header.get('page_format') != 2:
        raise TileIntegrityError(f'native page {owner}: not a compact page of this tile')
    edges = int(header['edges'])
    out = {key: cols[key] for key in ('free', 'route', 'route_id', 'eta', 'eta_id')}
    out['arc_off'] = widen_offsets(cols['arc_off'])
    for key in ('arc_out', 'dst_tile', 'dst_slot'):
        out[key] = widen_u32(cols[key])
    if header.get('static'):
        out['cls'] = np.zeros(edges, dtype=np.int8)
        for key in ('urban', 'inbound', 'dist_core_km'):
            out[key] = np.zeros(edges, dtype=np.float64)
    else:
        out.update({key: cols[key] for key in TRAFFIC_COLUMNS})
    offsets, shas = cols['detail_off'], cols['detail_sha']
    if len(offsets) != -(-edges // DETAIL_EDGES) + 1 or len(shas) != len(offsets) - 1:
        raise TileIntegrityError(f'native page {owner}: detail block directory does not match its edges')
    keys, lengths = np.empty(edges, dtype='<u8'), np.empty(edges, dtype='<f8')
    if len(offsets) > 1:
        first = int(offsets[0])
        data = read(first, int(offsets[-1]) - first)
        for b in range(len(offsets) - 1):
            lo, hi = int(offsets[b]) - first, int(offsets[b + 1]) - first
            k, n = detail_block(data[lo:hi], shas[b], owner, b, edges)
            keys[b * DETAIL_EDGES:b * DETAIL_EDGES + len(k)] = k
            lengths[b * DETAIL_EDGES:b * DETAIL_EDGES + len(n)] = n
    out['edge_key'], out['length_m'] = keys, lengths
    return out


class DetailColumn:
    """`edge_key` or `length_m` of a v2 page: indexable like the v1 column, loading only the blocks used.
    `fetch(blocks)` returns {block: (keys, lengths)}; `resolved` holds the blocks already fetched for this query
    (shared by the page's two detail columns)."""
    __slots__ = ('fetch', 'which', 'edges', 'dtype', 'resolved')

    def __init__(self, fetch, which, edges, resolved=None):
        self.fetch = fetch
        self.which = which
        self.edges = edges
        self.dtype = np.dtype('<u8') if which == 0 else np.dtype('<f8')
        self.resolved = {} if resolved is None else resolved

    def __len__(self):
        return self.edges

    def _blocks(self, blocks):
        missing = [b for b in blocks if b not in self.resolved]
        if missing:
            self.resolved.update(self.fetch(missing))
        return self.resolved

    def __getitem__(self, index):
        if isinstance(index, (int, np.integer)):
            index = int(index)
            if not 0 <= index < self.edges:
                raise IndexError('edge index out of range')
            block = index // DETAIL_EDGES
            return self._blocks((block,))[block][self.which][index - block * DETAIL_EDGES]
        index = np.asarray(index)
        if index.dtype.kind not in 'iu':
            raise TypeError('detail columns take integer indices')
        flat = index.reshape(-1).astype(np.int64)
        if len(flat) and (int(flat.min()) < 0 or int(flat.max()) >= self.edges):
            raise IndexError('edge index out of range')
        blocks = flat // DETAIL_EDGES
        out = np.empty(len(flat), dtype=self.dtype)
        wanted = np.unique(blocks).tolist()
        resolved = self._blocks(wanted)
        if len(wanted) == 1:
            out[:] = resolved[wanted[0]][self.which][flat - wanted[0] * DETAIL_EDGES]
        else:
            for block in wanted:
                sel = blocks == block
                out[sel] = resolved[block][self.which][flat[sel] - block * DETAIL_EDGES]
        return out[0] if index.ndim == 0 else out.reshape(index.shape)


# ---------------------------------------------------------------------------------------------------------
# Search cores and unpack blocks
# ---------------------------------------------------------------------------------------------------------

def _align8(n):
    return (n + 7) & ~7


def block_size(n_roots, n_leaves, n_te, n_eta, traffic, wide):
    """Exact byte size of an unpack block (see `opennav_tiles_unpack_blocks_v1`)."""
    sizes = [8 * n_te] * (5 if traffic else 3) + [8 * n_eta, 4 * (n_roots + 1), (4 if wide else 2) * n_te,
                                                  2 * n_leaves, 2 * n_leaves]
    off = 32
    for size in sizes:
        off = _align8(off) + size
    return off


def encode_block(owner, first_root, root_off, leaf_te, leaf_eta, t_local, t_key, t_length, t_free, t_u, t_krad,
                 eta, traffic):
    n_roots = len(root_off) - 1
    n_te, n_eta, n_leaves = len(t_key), len(eta), len(leaf_te)
    if n_te > U16_NONE + 1 or n_eta > U16_NONE + 1:
        raise TileIntegrityError(f'unpack block of tile {owner} is too large')
    wide = bool(n_te and int(t_local.max()) > U16_NONE)
    flags = (1 if traffic else 0) | (2 if wide else 0)
    out = bytearray(struct.pack('<4sHHIIIIII', _BLOCK_MAGIC, 1, flags, n_roots, n_leaves, n_te, n_eta,
                                first_root, owner))
    arrays = [t_key.astype('<u8'), t_length.astype('<f8'), t_free.astype('<f8')]
    if traffic:
        arrays += [t_u.astype('<f8'), t_krad.astype('<f8')]
    arrays += [eta.astype('<f8'), root_off.astype('<u4'), t_local.astype('<u4' if wide else '<u2'),
               leaf_te.astype('<u2'), leaf_eta.astype('<u2')]
    for array in arrays:
        out += b'\0' * (_align8(len(out)) - len(out))
        out += array.tobytes()
    if len(out) != block_size(n_roots, n_leaves, n_te, n_eta, traffic, wide):
        raise AssertionError('unpack block layout')
    return bytes(out)


def _root_leaves(library, ucols):
    """Leaf indices of every root, in path order (the expansion `opennav_tiles_unpack_core_v1` makes)."""
    tree_left, tree_right = np.ascontiguousarray(ucols['tree_left']), np.ascontiguousarray(ucols['tree_right'])
    roots = ucols['root_tree']
    width, n_tree, n_leaf = tree_left.dtype.itemsize, len(tree_left), len(ucols['leaf_edge'])
    buf = np.empty(4096, dtype=np.uint32)
    out = []
    for root in roots.tolist():
        while True:
            got = library.opennav_tiles_unpack_core_v1(root, tree_left.ctypes.data, tree_right.ctypes.data, n_tree,
                                                        width, n_leaf, buf.ctypes.data, len(buf))
            if got == -4:
                buf = np.empty(2 * len(buf), dtype=np.uint32)
                continue
            if got < 0:
                raise TileIntegrityError(f'invalid transit unpack tree (status {got})')
            out.append(buf[:got].copy())
            break
    return out


def rebase_core(core, base):
    """A v2 core chunk made with its unpack blocks at offset 0 (`compact_transit(..., base=0)`), moved to blocks at
    `base`: only the values of `ub_off` change (the header records dtypes, shapes and offsets, not values), so the
    bytes equal `compact_transit(..., base=base)`. Lets workers compact tiles before their offsets are known."""
    if not base:
        return core
    _header, layout = tile_layout(core)
    dt, _shape, offset, count = layout['ub_off']
    if dt != np.dtype('<u8'):
        raise TileIntegrityError('invalid unpack block directory')
    values = np.frombuffer(core, dtype='<u8', count=count, offset=offset) + np.uint64(base)
    out = bytearray(core)
    out[offset:offset + 8 * count] = values.tobytes()
    return bytes(out)


def compact_transit(core_blob, unpack_blob, owner, base, library, block_bytes=UNPACK_BLOCK_BYTES):
    """(blocks bytes, v2 core blob) for one tile's v1 transit chunks; the blocks start at `base` in
    transit.bin and the core chunk follows them."""
    core_header, ccols = decode_tile(core_blob)
    unpack_header, ucols = decode_tile(unpack_blob)
    if (core_header.get('tile_id'), core_header.get('kind'), unpack_header.get('tile_id'),
            unpack_header.get('kind')) != (owner, 'core', owner, 'unpack'):
        raise TileIntegrityError(f'incorrect transit chunks for tile {owner}')
    core_arcs = len(ccols['arc_out'])
    leaves = _root_leaves(library, ucols)
    if len(leaves) != core_arcs:
        raise TileIntegrityError(f'transit unpack roots of tile {owner} do not match its core')
    leaf_edge = ucols['leaf_edge'].astype(np.int64)
    leaf_eta_id = ucols['leaf_eta_id'].astype(np.int64)
    t_u = ucols['t_u']
    # greedy: consecutive roots until the next one would push the block past `block_bytes`
    starts = []
    te_seen, eta_seen = set(), set()
    n_roots = n_leaves = 0
    traffic = False
    for root, lv in enumerate(leaves):
        te = set(leaf_edge[lv].tolist())
        et = set(leaf_eta_id[lv].tolist())
        new_te, new_eta = te - te_seen, et - eta_seen
        tr = traffic or bool(np.any(t_u[list(new_te)])) if new_te else traffic
        size = block_size(n_roots + 1, n_leaves + len(lv), len(te_seen) + len(new_te), len(eta_seen) + len(new_eta),
                          tr, True)
        if n_roots and size > block_bytes:
            starts.append(root)
            te_seen, eta_seen = set(te), set(et)
            n_roots, n_leaves = 1, len(lv)
            traffic = bool(np.any(t_u[list(te)])) if te else False
            continue
        if not starts:
            starts.append(root)
        te_seen |= new_te
        eta_seen |= new_eta
        n_roots += 1
        n_leaves += len(lv)
        traffic = tr
    bounds = starts + [core_arcs]
    parts, offsets, sizes = [], [], []
    shas = np.zeros((len(starts), 32), dtype=np.uint8)
    at = base
    for b, (r0, r1) in enumerate(zip(bounds[:-1], bounds[1:])):
        lv = leaves[r0:r1]
        all_leaves = np.concatenate(lv) if lv else np.zeros(0, dtype=np.uint32)
        root_off = np.zeros(r1 - r0 + 1, dtype=np.int64)
        root_off[1:] = np.cumsum([len(x) for x in lv])
        te_ids, leaf_te = np.unique(leaf_edge[all_leaves], return_inverse=True)
        eta_ids, leaf_eta = np.unique(leaf_eta_id[all_leaves], return_inverse=True)
        block_traffic = bool(np.any(t_u[te_ids]))
        data = encode_block(owner, r0, root_off, leaf_te.ravel(), leaf_eta.ravel(), ucols['t_local'][te_ids],
                            ucols['t_key'][te_ids], ucols['t_length'][te_ids], ucols['t_free'][te_ids],
                            t_u[te_ids], ucols['t_krad'][te_ids], ucols['eta'][eta_ids], block_traffic)
        parts.append(data)
        offsets.append(at)
        sizes.append(len(data))
        shas[b] = np.frombuffer(hashlib.sha256(data).digest(), dtype=np.uint8)
        at += len(data)
    ca, cb = ccols['ca'], ccols['cb']
    static = not bool(np.any(ca)) and not bool(np.any(cb))
    out = {key: ccols[key] for key in ('arc_off', 'arc_out', 'c0', 'dst_tile', 'dst_slot')}
    if not static:
        out.update(ca=ca, cb=cb)
    out.update(ub_root=np.asarray(bounds, dtype=np.uint32), ub_off=np.asarray(offsets, dtype=np.uint64),
               ub_size=np.asarray(sizes, dtype=np.uint32), ub_sha=shas)
    header = {key: core_header[key] for key in ('tile_id', 'kind', 'orig_edges', 'core_edges', 'ghosts')}
    core = encode_tile(dict(header, core_format=2, static=static), out)
    return b''.join(parts), core


# ---------------------------------------------------------------------------------------------------------
# v3 search cores (binary header, narrowed columns, relative block directory)
# ---------------------------------------------------------------------------------------------------------

_CORE_V3_MAGIC = b'ONC3'
_CORE_V3_HEADER = struct.Struct('<4sHHIIIIII')


def _narrow_ids(*columns):
    """The u16 forms of u32 id columns (NONE32 as 0xFFFF) if every one fits, else None."""
    out = []
    for values in columns:
        narrow = narrow_u32(np.asarray(values, dtype=np.uint32))
        if narrow.dtype != np.uint16:
            return None
        out.append(narrow)
    return out


def encode_core_v3(owner, orig_edges, core_edges, ghosts, arc_off, arc_out, c0, ca, cb, dst_tile, dst_slot,
                   ub_root, ub_rel, ub_sha):
    """A v3 core chunk (read by `native/src/chunks.rs`, `Core::parse_v3`). Little-endian; every array starts at a
    multiple of 8 bytes; the length is exact:

        0  b"ONC3" | version u16 (1) | flags u16 (bit 0: ca/cb present, bit 1: u16 ids)
        8  tile u32 | orig_edges u32 | core_edges u32 | ghosts u32 | core_arcs u32 | n_blocks u32
        32 c0 f64[arcs], [ca f64[arcs], cb f64[arcs]], arc_off u32[core_edges + ghosts + 1],
           ub_root u32[n_blocks + 1], ub_off u32[n_blocks + 1] (relative to the tile's first block),
           arc_out, dst_tile, dst_slot (u16 with 0xFFFF for NONE32, or u32), ub_sha u8[32 n_blocks]

    `ca`/`cb` None: a core without traffic (both all zero). Values are v2's, bit for bit."""
    arcs = len(arc_out)
    slots = core_edges + ghosts
    arc_off = np.asarray(arc_off)
    if (len(arc_off) != slots + 1 or len(c0) != arcs or len(dst_tile) != core_edges or len(dst_slot) != core_edges
            or (arcs and (int(arc_off.min()) < 0 or int(arc_off.max()) > 0xFFFFFFFF))):
        raise TileIntegrityError(f'transit core {owner}: cannot encode a v3 core')
    n_blocks = len(ub_root) - 1
    if len(ub_rel) != n_blocks + 1 or np.asarray(ub_sha).shape != (n_blocks, 32):
        raise TileIntegrityError(f'transit core {owner}: invalid unpack block directory')
    affine = ca is not None
    ids = _narrow_ids(arc_out, dst_tile, dst_slot)
    flags = (1 if affine else 0) | (2 if ids is not None else 0)
    if ids is None:
        ids = [np.asarray(x, dtype=np.uint32) for x in (arc_out, dst_tile, dst_slot)]
    arrays = [np.asarray(c0, dtype='<f8')]
    if affine:
        arrays += [np.asarray(ca, dtype='<f8'), np.asarray(cb, dtype='<f8')]
    arrays += [arc_off.astype('<u4'), np.asarray(ub_root, dtype='<u4'), np.asarray(ub_rel, dtype='<u4')]
    arrays += [x.astype(x.dtype.newbyteorder('<')) for x in ids] + [np.asarray(ub_sha, dtype=np.uint8)]
    out = bytearray(_CORE_V3_HEADER.pack(_CORE_V3_MAGIC, 1, flags, owner, orig_edges, core_edges, ghosts, arcs,
                                         n_blocks))
    for array in arrays:
        out += b'\0' * (_align8(len(out)) - len(out))
        out += np.ascontiguousarray(array).tobytes()
    return bytes(out)


def decode_core_v3(blob):
    """(header, columns) of a v3 core chunk, columns in the v2 types (for tools and tests; the router reads v3
    cores natively)."""
    if len(blob) < _CORE_V3_HEADER.size:
        raise TileIntegrityError('not a v3 core')
    magic, version, flags, owner, orig_edges, core_edges, ghosts, arcs, n_blocks = _CORE_V3_HEADER.unpack_from(blob)
    if magic != _CORE_V3_MAGIC or version != 1 or flags & ~3:
        raise TileIntegrityError('not a v3 core')
    affine, narrow = bool(flags & 1), bool(flags & 2)
    idt = '<u2' if narrow else '<u4'
    spec = [('c0', '<f8', arcs)] + ([('ca', '<f8', arcs), ('cb', '<f8', arcs)] if affine else []) + [
        ('arc_off', '<u4', core_edges + ghosts + 1), ('ub_root', '<u4', n_blocks + 1), ('ub_rel', '<u4', n_blocks + 1),
        ('arc_out', idt, arcs), ('dst_tile', idt, core_edges), ('dst_slot', idt, core_edges),
        ('ub_sha', 'u1', 32 * n_blocks)]
    off, cols = _CORE_V3_HEADER.size, {}
    for name, dt, count in spec:
        off = _align8(off)
        cols[name] = np.frombuffer(blob, dtype=dt, count=count, offset=off)
        off += cols[name].nbytes
    if off != len(blob):
        raise TileIntegrityError('v3 core length does not match its header')
    cols['arc_off'] = widen_offsets(cols['arc_off'])
    for key in ('arc_out', 'dst_tile', 'dst_slot'):
        cols[key] = widen_u32(cols[key]) if narrow else cols[key].astype(np.uint32)
    cols['ub_sha'] = cols['ub_sha'].reshape(n_blocks, 32)
    header = dict(tile_id=owner, kind='core', orig_edges=orig_edges, core_edges=core_edges, ghosts=ghosts,
                  core_format=3, static=not affine, narrow=narrow)
    return header, cols


def core_v2_to_v3(core, span_first):
    """The v3 chunk of a v2 core chunk whose unpack blocks start at `span_first` in transit.bin."""
    header, cols = decode_tile(core)
    if header.get('kind') != 'core' or header.get('core_format') != 2:
        raise TileIntegrityError('not a v2 core')
    n_blocks = len(cols['ub_root']) - 1
    rel = np.zeros(n_blocks + 1, dtype=np.int64)
    if n_blocks:
        starts = cols['ub_off'].astype(np.int64) - int(span_first)
        ends = starts + cols['ub_size'].astype(np.int64)
        if starts[0] != 0 or (n_blocks > 1 and not np.array_equal(starts[1:], ends[:-1])):
            raise TileIntegrityError(f"transit core {header.get('tile_id')}: unpack blocks are not contiguous")
        rel[1:] = ends
    static = bool(header.get('static'))
    return encode_core_v3(int(header['tile_id']), int(header['orig_edges']), int(header['core_edges']),
                          int(header['ghosts']), cols['arc_off'], cols['arc_out'], cols['c0'],
                          None if static else cols['ca'], None if static else cols['cb'], cols['dst_tile'],
                          cols['dst_slot'], cols['ub_root'], rel, cols['ub_sha'])


def upgrade_sidecar(store, src, dst, params=None, *, log=None):
    """Write a v3 sidecar `dst` from the compact v2 sidecar `src`: every search core rewritten as a v3 core
    (`core_v2_to_v3`), each checked against the index first; unpack blocks copied byte for byte; every other file
    shared (hard-linked where the file system allows). Returns size statistics."""
    from .native_pages import _publish_index, _read_index
    from ..engine.profile import Params

    params = params or Params.load()
    src, dst = Path(src), Path(dst)
    index = _read_index(store, src, params)
    if index.get('format') != FORMAT_V2 or index.get('transit_core_v2') is None:
        raise TileMismatchError('the source sidecar is not a compact v2 sidecar with transit cores')
    dst.mkdir(parents=True, exist_ok=False)
    stats = dict(cores=0, core_bytes_v2=0, core_bytes_v3=0, narrow_cores=0, static_cores=0, unpack_block_bytes=0)
    transit = []
    with BoundedReader(src / 'transit.bin') as stream, (dst / 'transit.bin').open('xb') as out:
        for owner, pair in enumerate(index['transit_core_v2']):
            if pair is None:
                transit.append(None)
                continue
            (core_at, core_size, digest), (first, total) = pair
            core = _read(stream, pair[0], f'transit core {owner}')
            stream.seek(first)
            blocks = stream.read(total)
            if len(blocks) != total:
                raise TileIntegrityError(f'transit unpack {owner}: short read')
            v3 = core_v2_to_v3(core, first)
            base = out.tell()
            out.write(blocks)
            at = out.tell()
            out.write(v3)
            transit.append([[at, len(v3), sha256_bytes(v3)], [base, total]])
            header, _ = decode_core_v3(v3)
            stats['cores'] += 1
            stats['core_bytes_v2'] += core_size
            stats['core_bytes_v3'] += len(v3)
            stats['narrow_cores'] += int(header['narrow'])
            stats['static_cores'] += int(header['static'])
            stats['unpack_block_bytes'] += total
            if log and (owner + 1) % 500 == 0:
                log(f'v3 cores: {owner + 1}/{len(index["transit_core_v2"])}')
    for name in ('pages.bin', 'details.bin', 'snap.bin', 'bounds.bin', 'landmarks.bin', 'components.bin'):
        if (src / name).exists():
            _link_or_copy(src / name, dst / name)
    out_index = {key: value for key, value in index.items() if key not in ('manifest_hash', 'transit_core_v2')}
    out_index.update(format=FORMAT_V3, transit_core_v3=transit)
    _publish_index(dst, out_index)
    return stats


# ---------------------------------------------------------------------------------------------------------
# Conversion
# ---------------------------------------------------------------------------------------------------------

def _link_or_copy(src, dst):
    try:
        os.link(src, dst)
    except OSError:
        shutil.copyfile(src, dst)


def _read(stream, entry, what):
    offset, size, digest = entry
    stream.seek(offset)
    data = stream.read(size)
    if len(data) != size or sha256_bytes(data) != digest:
        raise TileIntegrityError(f'{what}: SHA-256 does not match the index')
    return data


_CONVERT = {}


def unpack_library(library=None):
    """The tile library with `opennav_tiles_unpack_core_v1` declared (cached per process and path)."""
    from .native import _library, tile_library_path
    if library is not None and not isinstance(library, (str, Path)):
        lib = library
    else:
        key = str(library or tile_library_path())
        lib = _CONVERT.get(key)
        if lib is not None:
            return lib
        lib = _CONVERT[key] = _library(key)
    lib.opennav_tiles_unpack_core_v1.argtypes = [ct.c_uint32, ct.c_void_p, ct.c_void_p, ct.c_size_t,
                                                 ct.c_uint32, ct.c_size_t, ct.c_void_p, ct.c_size_t]
    lib.opennav_tiles_unpack_core_v1.restype = ct.c_int32
    return lib


def _source(path):
    """One open reader per process and file (conversion workers)."""
    key = ('reader', str(path))
    reader = _CONVERT.get(key)
    if reader is None:
        reader = _CONVERT[key] = BoundedReader(path)
    return reader


def _convert_page(task):
    src, owner, entry, detail_base = task
    blob = _read(_source(Path(src) / 'pages.bin'), entry, f'native page {owner}')
    page, details = compact_page(blob, owner, detail_base)
    return page, details, len(blob)


def _convert_transit(task):
    src, owner, pair, library, block_bytes = task
    if pair is None:
        return None
    stream = _source(Path(src) / 'transit.bin')
    core_blob = _read(stream, pair[0], f'transit core {owner}')
    unpack_blob = _read(stream, pair[1], f'transit unpack {owner}')
    blocks, core = compact_transit(core_blob, unpack_blob, owner, 0, unpack_library(library), block_bytes)
    return blocks, core, len(core_blob) + len(unpack_blob)


def _results(fn, tasks, workers):
    """fn over tasks, in task order: in this process, or over `workers` processes with a bounded window."""
    if workers <= 1:
        for task in tasks:
            yield fn(task)
        return
    from .native_pages import _ordered, _pool
    pool = _pool(workers)
    try:
        yield from _ordered(pool, fn, tasks, workers)
    finally:
        pool.shutdown(cancel_futures=True)


def detail_bases(store):
    """Offset in details.bin of each page's first detail block: 16 bytes per edge (key + length), tile order."""
    edges = np.array([int(tile['edges']) for tile in store.tiles], dtype=np.int64)
    return (16 * (np.cumsum(edges) - edges)).tolist()


class TransitV2Writer:
    """Appends each tile's v2 unpack blocks and core chunk (made with blocks at 0) to transit.bin in tile order,
    moving the core's block directory to where the blocks land; keeps the index entries. `core_format=3` writes
    each core as a v3 core (`core_v2_to_v3`) instead; the unpack blocks are the same bytes."""

    def __init__(self, path, core_format=2):
        if core_format not in (2, 3):
            raise ValueError('core_format must be 2 or 3')
        self.out = Path(path).open('xb')
        self.entries = []
        self.core_format = core_format
        self.stats = dict(cores_v2=0, cores_v3=0, unpack_blocks=0, unpack_block_bytes=0, static_cores=0,
                          transit_tiles=0)

    def add(self, compacted):
        if compacted is None:
            self.entries.append(None)
            return
        blocks, core = compacted
        base = self.out.tell()
        core = rebase_core(core, base)
        core_header, core_layout = tile_layout(core)
        st = self.stats
        st['cores_v2'] += len(core)
        if self.core_format == 3:
            core = core_v2_to_v3(core, base)
            st['cores_v3'] += len(core)
        self.out.write(blocks)
        core_at = self.out.tell()
        self.out.write(core)
        self.entries.append([[core_at, len(core), sha256_bytes(core)], [base, len(blocks)]])
        st['unpack_block_bytes'] += len(blocks)
        st['unpack_blocks'] += int(core_layout['ub_size'][3])
        st['static_cores'] += int(core_header['static'])
        st['transit_tiles'] += 1

    def close(self):
        self.out.close()


def convert_sidecar(store, src, dst, params=None, *, library=None, log=None, block_bytes=UNPACK_BLOCK_BYTES,
                    workers=1, core_format=2):
    """Write a compact (v2) sidecar `dst` from the v1 sidecar `src` of the same package and parameters. The
    bound graph, landmarks, weak components and snap blocks are shared (hard-linked where the file system allows). Returns
    size statistics. `core_format=3` writes a v3 sidecar (`FORMAT_V3`: the same files with v3 search cores).

    `workers > 1` compacts pages and transit chunks in that many processes; the files are written in tile order
    and are byte-identical to `workers=1` (detail offsets are 16 bytes per edge, known in advance; each core is
    made with its blocks at offset 0 and moved by `rebase_core`)."""
    from .native_pages import _publish_index, _read_index
    from ..engine.profile import Params

    params = params or Params.load()
    src, dst = Path(src), Path(dst)
    index = _read_index(store, src, params)
    if index.get('format') != FORMAT_V1:
        raise TileMismatchError('the source sidecar is not a v1 sidecar')
    if workers <= 1:
        library = unpack_library(library)
    elif library is not None and not isinstance(library, (str, Path)):
        library = getattr(library, '_name', None)  # workers load the library themselves, by path
    dst.mkdir(parents=True, exist_ok=False)
    stats = dict(pages_v1=0, pages_v2=0, details=0, static_pages=0, transit_v1=0, cores_v2=0, unpack_blocks=0,
                 unpack_block_bytes=0, static_cores=0)
    pages = []
    bases = detail_bases(store)
    try:
        with (dst / 'pages.bin').open('xb') as out_pages, (dst / 'details.bin').open('xb') as out_details:
            tasks = ((str(src), owner, entry, bases[owner]) for owner, entry in enumerate(index['pages']))
            for owner, (page, details, v1_bytes) in enumerate(_results(_convert_page, tasks, workers)):
                if out_details.tell() != bases[owner]:
                    raise TileIntegrityError(f'native page {owner}: edge count does not match the package')
                out_details.write(details)
                pages.append([out_pages.tell(), len(page), sha256_bytes(page)])
                out_pages.write(page)
                stats['pages_v1'] += v1_bytes
                stats['pages_v2'] += len(page)
                stats['details'] += len(details)
                stats['static_pages'] += int(tile_layout(page)[0]['static'])
                if log and (owner + 1) % 200 == 0:
                    log(f'compact pages: {owner + 1}/{len(index["pages"])}')
        transit = None
        if index.get('transit_core_v1') is not None:
            writer = TransitV2Writer(dst / 'transit.bin', core_format)
            try:
                tasks = ((str(src), owner, pair, library if workers <= 1 else (str(library) if library else None),
                          block_bytes) for owner, pair in enumerate(index['transit_core_v1']))
                for owner, got in enumerate(_results(_convert_transit, tasks, workers)):
                    if got is not None:
                        stats['transit_v1'] += got[2]
                        got = got[:2]
                    writer.add(got)
                    if log and (owner + 1) % 200 == 0:
                        log(f'compact transit: {owner + 1}/{len(index["transit_core_v1"])}')
            finally:
                writer.close()
            transit = writer.entries
            for key in ('cores_v2', 'cores_v3', 'unpack_blocks', 'unpack_block_bytes', 'static_cores'):
                stats[key] = writer.stats[key]
    finally:
        for key in [k for k in _CONVERT if isinstance(k, tuple)]:
            _CONVERT.pop(key).close()
    for name in ('snap.bin', 'bounds.bin', 'landmarks.bin', 'components.bin'):
        if (src / name).exists():
            _link_or_copy(src / name, dst / name)
    out_index = {key: value for key, value in index.items() if key not in ('manifest_hash', 'transit_core_v1')}
    out_index.update(format=FORMAT_V3 if core_format == 3 else FORMAT_V2, pages=pages, details=stats['details'],
                     detail_edges=DETAIL_EDGES)
    if transit is not None:
        out_index[TRANSIT_KEYS[core_format]] = transit
    _publish_index(dst, out_index)
    return stats


def index_summary(directory):
    """Format and file sizes of a sidecar, for reports."""
    directory = Path(directory)
    index = json.loads((directory / 'index.json').read_text())
    files = {p.name: p.stat().st_size for p in directory.iterdir() if p.is_file()}
    return dict(format=index.get('format'), files=files, total=sum(files.values()))
