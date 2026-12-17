"""Tile file container: magic, JSON header, 64-byte-aligned raw little-endian numpy columns.

No pickle, no pyarrow. The header names every column with dtype, shape and offset, so a reader needs
nothing else, and carries the tile id and data_version so a tile cannot be read under another package.
Whole-file integrity is the SHA-256 in the manifest (checked by `TileStore`); this module checks
structure (magic, bounds, dtypes) so a corrupt file fails with `TileIntegrityError`, not garbage.
"""
from __future__ import annotations

import json
import math
import struct

import numpy as np

from .keys import TileIntegrityError

MAGIC = b"OTILE001"
SCHEMA_VERSION = 1
ALIGN = 64


def _pad(n: int) -> int:
    return (-n) % ALIGN


def encode_tile(header: dict, columns: dict[str, np.ndarray]) -> bytes:
    """Serialise. `header` is JSON-able extra metadata; columns are written in sorted name order so the
    bytes depend only on content."""
    # column offsets depend on the header length, which depends on the offsets: iterate to a fixed point
    names = sorted(columns)
    arrays = {}
    for n in names:
        a = np.ascontiguousarray(columns[n])
        if a.dtype.byteorder == ">":
            a = a.astype(a.dtype.newbyteorder("<"))
        arrays[n] = a

    def build(base: int):
        off = base
        meta = {}
        for n in names:
            a = arrays[n]
            off += _pad(off)
            meta[n] = {"dtype": a.dtype.str, "shape": list(a.shape), "offset": off, "nbytes": int(a.nbytes)}
            off += a.nbytes
        return meta, off

    base = 12
    for _ in range(8):
        meta, _end = build(base)
        hdr = json.dumps({"schema": SCHEMA_VERSION, **header, "columns": meta}, sort_keys=True,
                         separators=(",", ":")).encode()
        new_base = 12 + len(hdr)
        new_base += _pad(new_base)
        if new_base == base:
            break
        base = new_base
    else:  # pragma: no cover - the header length converges in two passes in practice
        raise TileIntegrityError("tile header layout did not converge")
    out = bytearray(MAGIC + struct.pack("<I", len(hdr)) + hdr)
    out += b"\0" * _pad(len(out))
    for n in names:
        m = meta[n]
        out += b"\0" * (m["offset"] - len(out))
        out += arrays[n].tobytes()
    return bytes(out)


_DTYPES: dict[str, np.dtype] = {}


def _dtype(text: str) -> np.dtype:
    dt = _DTYPES.get(text)
    if dt is None:
        dt = np.dtype(text)
        if len(_DTYPES) < 256:
            _DTYPES[text] = dt
    return dt


def tile_layout(buf: bytes) -> tuple[dict, dict[str, tuple[np.dtype, list, int, int]]]:
    """Parse and check the header of `buf` without building arrays: (header, {column: (dtype, shape, offset,
    count)}). Raises exactly what `decode_tile` raises for a bad header or column."""
    if len(buf) < 12 or buf[:8] != MAGIC:
        raise TileIntegrityError("not a tile file (bad magic)")
    (hlen,) = struct.unpack("<I", buf[8:12])
    if 12 + hlen > len(buf):
        raise TileIntegrityError("tile header runs past end of file")
    try:
        header = json.loads(buf[12:12 + hlen])
    except ValueError as e:
        raise TileIntegrityError(f"tile header is not valid JSON: {e}") from None
    if header.get("schema") != SCHEMA_VERSION:
        raise TileIntegrityError(f"unsupported tile schema {header.get('schema')!r} (this reader: {SCHEMA_VERSION})")
    layout = {}
    size = len(buf)
    for name, m in header["columns"].items():
        dt = _dtype(m["dtype"])
        if dt.byteorder == ">":
            raise TileIntegrityError(f"column {name} is big-endian")
        shape = m["shape"]
        count = (shape[0] if len(shape) == 1 else math.prod(shape)) if shape else 1
        offset = m["offset"]
        if offset < 0 or offset + count * dt.itemsize > size or count * dt.itemsize != m["nbytes"]:
            raise TileIntegrityError(f"column {name} lies outside the file")
        layout[name] = (dt, shape, offset, count)
    return header, layout


def layout_columns(buf: bytes, layout: dict) -> dict[str, np.ndarray]:
    """The arrays of a `tile_layout`: read-only views onto `buf`."""
    cols = {}
    for name, (dt, shape, offset, count) in layout.items():
        array = np.frombuffer(buf, dtype=dt, count=count, offset=offset)
        cols[name] = array if len(shape) == 1 else array.reshape(shape)
    return cols


def decode_tile(buf: bytes) -> tuple[dict, dict[str, np.ndarray]]:
    """Parse. Arrays are read-only views onto `buf` (which the caller must keep alive)."""
    header, layout = tile_layout(buf)
    return header, layout_columns(buf, layout)
