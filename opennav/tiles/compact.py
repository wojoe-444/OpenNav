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

Every piece is checked by SHA-256 before use, so a v2 sidecar fails closed exactly like v1. See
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


def convert_sidecar(store, src, dst, params=None, *, library=None, log=None, block_bytes=UNPACK_BLOCK_BYTES):
    """Write a compact (v2) sidecar `dst` from the v1 sidecar `src` of the same package and parameters. The
    bound graph, landmarks, weak components and snap blocks are shared (hard-linked where the file system allows). Returns
    size statistics."""
    from .native import _library, tile_library_path
    from .native_pages import _publish_index, _read_index
    from ..engine.profile import Params

    params = params or Params.load()
    src, dst = Path(src), Path(dst)
    index = _read_index(store, src, params)
    if index.get('format') != FORMAT_V1:
        raise TileMismatchError('the source sidecar is not a v1 sidecar')
    library = library if library is not None and not isinstance(library, (str, Path)) else _library(
        library or tile_library_path())
    library.opennav_tiles_unpack_core_v1.argtypes = [ct.c_uint32, ct.c_void_p, ct.c_void_p, ct.c_size_t,
                                                     ct.c_uint32, ct.c_size_t, ct.c_void_p, ct.c_size_t]
    library.opennav_tiles_unpack_core_v1.restype = ct.c_int32
    dst.mkdir(parents=True, exist_ok=False)
    stats = dict(pages_v1=0, pages_v2=0, details=0, static_pages=0, transit_v1=0, cores_v2=0, unpack_blocks=0,
                 unpack_block_bytes=0, static_cores=0)
    pages = []
    with BoundedReader(src / 'pages.bin') as stream, (dst / 'pages.bin').open('xb') as out_pages, \
            (dst / 'details.bin').open('xb') as out_details:
        for owner, entry in enumerate(index['pages']):
            blob = _read(stream, entry, f'native page {owner}')
            page, details = compact_page(blob, owner, out_details.tell())
            out_details.write(details)
            pages.append([out_pages.tell(), len(page), sha256_bytes(page)])
            out_pages.write(page)
            stats['pages_v1'] += len(blob)
            stats['pages_v2'] += len(page)
            stats['details'] += len(details)
            stats['static_pages'] += int(tile_layout(page)[0]['static'])
            if log and (owner + 1) % 200 == 0:
                log(f'compact pages: {owner + 1}/{len(index["pages"])}')
    transit = None
    if index.get('transit_core_v1') is not None:
        transit = []
        with BoundedReader(src / 'transit.bin') as stream, (dst / 'transit.bin').open('xb') as out:
            for owner, pair in enumerate(index['transit_core_v1']):
                if pair is None:
                    transit.append(None)
                    continue
                core_blob = _read(stream, pair[0], f'transit core {owner}')
                unpack_blob = _read(stream, pair[1], f'transit unpack {owner}')
                base = out.tell()
                blocks, core = compact_transit(core_blob, unpack_blob, owner, base, library, block_bytes)
                out.write(blocks)
                core_at = out.tell()
                out.write(core)
                transit.append([[core_at, len(core), sha256_bytes(core)], [base, len(blocks)]])
                stats['transit_v1'] += len(core_blob) + len(unpack_blob)
                stats['cores_v2'] += len(core)
                stats['unpack_block_bytes'] += len(blocks)
                core_header, core_layout = tile_layout(core)
                stats['unpack_blocks'] += int(core_layout['ub_size'][3])
                stats['static_cores'] += int(core_header['static'])
                if log and (owner + 1) % 200 == 0:
                    log(f'compact transit: {owner + 1}/{len(index["transit_core_v1"])}')
    for name in ('snap.bin', 'bounds.bin', 'landmarks.bin', 'components.bin'):
        if (src / name).exists():
            _link_or_copy(src / name, dst / name)
    out_index = {key: value for key, value in index.items() if key not in ('manifest_hash', 'transit_core_v1')}
    out_index.update(format=FORMAT_V2, pages=pages, details=stats['details'], detail_edges=DETAIL_EDGES)
    if transit is not None:
        out_index['transit_core_v2'] = transit
    _publish_index(dst, out_index)
    return stats


def index_summary(directory):
    """Format and file sizes of a sidecar, for reports."""
    directory = Path(directory)
    index = json.loads((directory / 'index.json').read_text())
    files = {p.name: p.stat().st_size for p in directory.iterdir() if p.is_file()}
    return dict(format=index.get('format'), files=files, total=sum(files.values()))
