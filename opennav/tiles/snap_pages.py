"""Checked, spatially packed snap blocks. Only the tile directory and nearby blocks are read."""
from __future__ import annotations

from collections import OrderedDict
from pathlib import Path
import weakref

import numpy as np

from .fileio import BoundedReader
from .format import decode_tile, encode_tile
from .keys import TileIntegrityError, sha256_bytes
from .snap import densify

BLOCK_EDGES = 128


def _blocks(tile):
    """Sort-tile-recursive packing by box center. Bounds always cover the entire geometry."""
    boxes = tile.bbox()
    strips = max(1, int(np.ceil(np.sqrt(len(boxes) / BLOCK_EDGES))))
    by_lat = np.argsort(boxes[:, 0] + boxes[:, 1], kind='stable')
    for strip in np.array_split(by_lat, strips):
        indices = strip[np.argsort(boxes[strip, 2] + boxes[strip, 3], kind='stable')]
        for start in range(0, len(indices), BLOCK_EDGES):
            yield indices[start:start + BLOCK_EDGES]


def snap_page_parts(tile):
    """Encode one tile's snap blocks (full-precision vertices for selection, original polylines for
    projection) without writing them: `(bounds, blocks)`, blocks = [(bytes, sha256 hex)]."""
    bounds, blocks = [], []
    for indices in _blocks(tile):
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


def write_snap_parts(tile_id, bounds, blocks, stream):
    """Write encoded blocks at the stream's position, then their directory; return its index entry."""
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


def write_snap_pages(tile, stream):
    """Write full-precision vertices for selection, original polylines for projection, then a directory."""
    return write_snap_parts(tile.id, *snap_page_parts(tile), stream)


class SnapPages:
    """One LRU for directories and blocks. All views share one charged bytes buffer per entry."""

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
