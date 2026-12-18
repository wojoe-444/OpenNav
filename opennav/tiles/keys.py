"""Stable identifiers and the Morton (Z-order) partition code.

Keys are 64-bit hashes of *content*, never of build order, so the same Overture release gives the same
keys whatever the parquet row order was.

Deviation from docs/national-tiles.md section 4.1: the monolithic `RoadGraph` does not keep Overture
connector ids, so `edge_key` hashes `(segment_id, piece ordinal, direction)` and `node_key` hashes the
smallest incident piece end `(segment_id, piece ordinal, end)`. Both are stable for as long as the
segment's connector list is, which is the same stability the connector-based keys would have.
"""
from __future__ import annotations

import hashlib

import numpy as np

NONE32 = 0xFFFFFFFF


class TileError(Exception):
    """Base class for tile package problems."""


class TileIntegrityError(TileError):
    """A file or manifest does not match the hashes, sizes or versions the package promises."""


class TileMismatchError(TileError):
    """The package is intact but not usable with the requested parameters or profile."""


class SnapError(TileError, ValueError):
    """No admissible road within the snap radius."""


class NoRouteError(SnapError):
    """Both points snapped, but no route connects them (different components, or a one-way trap). A `SnapError`
    subclass, so callers that catch `SnapError` behave as before; reports count it apart from snap failures."""


class SearchLimitError(TileError, ValueError):
    """A query touched more states than the configured cap."""


def h64(*parts) -> int:
    """64-bit blake2b of the parts; 0 is reserved for "none" and never returned."""
    s = "\x1f".join(str(p) for p in parts).encode()
    v = int.from_bytes(hashlib.blake2b(s, digest_size=8).digest(), "little")
    return v or 1


def edge_key(seg_id: str, piece: int, forward: bool) -> int:
    return h64("e", seg_id, int(piece), 1 if forward else 0)


def piece_key(seg_id: str, piece: int) -> int:
    return h64("p", seg_id, int(piece))


def node_key_from_end(seg_id: str, piece: int, end: int) -> int:
    return h64("n", seg_id, int(piece), int(end))


def _spread(x: np.ndarray) -> np.ndarray:
    """Spread the low 32 bits of x so bit i moves to bit 2i."""
    x = x.astype(np.uint64) & np.uint64(0xFFFFFFFF)
    x = (x | (x << np.uint64(16))) & np.uint64(0x0000FFFF0000FFFF)
    x = (x | (x << np.uint64(8))) & np.uint64(0x00FF00FF00FF00FF)
    x = (x | (x << np.uint64(4))) & np.uint64(0x0F0F0F0F0F0F0F0F)
    x = (x | (x << np.uint64(2))) & np.uint64(0x3333333333333333)
    x = (x | (x << np.uint64(1))) & np.uint64(0x5555555555555555)
    return x


def morton(lat, lon) -> np.ndarray:
    """64-bit Morton code of coordinates, 32 bits per axis, longitude in the odd bits.

    Bit 63 is the top longitude bit: codes >= 2**63 are exactly the points with lon >= 0, so a boundary
    at 2**63 is the vertical line lon = 0 (the two-tile test fixture relies on this).
    """
    lat = np.atleast_1d(np.asarray(lat, dtype=np.float64))
    lon = np.atleast_1d(np.asarray(lon, dtype=np.float64))
    top = float(2 ** 32)
    qx = np.clip(np.floor((lon + 180.0) / 360.0 * top), 0, top - 1).astype(np.uint64)
    qy = np.clip(np.floor((lat + 90.0) / 180.0 * top), 0, top - 1).astype(np.uint64)
    return (_spread(qx) << np.uint64(1)) | _spread(qy)


def sha256_bytes(b: bytes | memoryview) -> str:
    return hashlib.sha256(b).hexdigest()
