"""Batch trip scheduling (design 9.2/9.4), standard library only: the coordinator never imports numpy.

Shared by the measured workload (`opennav.measure.workload`) and the tile batch router (`opennav.tiles.batch`).
A schedule only decides *which worker routes which trip when*. Trip indices are fixed before dispatch and every
result is written back by index, so no schedule changes any output (gate G5: SHA-256 equal to `input`).

Two-level OD locality ("od"):

1. Order. Origins are grouped into *supercells* of `super_tiles` consecutive package tiles (tiles are contiguous
   Morton ranges, so a supercell is a compact region of roughly constant edge count); without a package, a
   Morton cell of the origin point. The default, `DEFAULT_SUPER_TILES` (256; `OPENNAV_SUPER_TILES` overrides
   it), is a fixed tile count, not a share of the package: a supercell should be wider than a regional trip, so
   that trips into one destination tile from all around it run together, and tiles have about the same edge
   count everywhere. Measured (docs/multistate-results.md section 17): 256 read 0.7-7 % fewer bytes than 32 on
   the multi-state package and on Atlanta, except +0.8 % on the densest trip set at a tight budget. On a
   package of at most 256 tiles it is one supercell. Inside a supercell, trips are ordered by the destination's Morton code, so
   consecutive trips share destination pages and the long-distance cores between the two regions, then by origin
   tile and input index. The destination sweep alternates direction from one supercell to the next
   (boustrophedon), so a supercell's last destinations are the next one's first.
2. Macro-blocks. The ordered list is cut into `blocks` contiguous runs of about equal *estimated cost*
   (`trip_weight`: 1 + great-circle km / 200, since a long trip pages in far more than a short one; measured
   per-trip CPU on the multi-state package fits 1 + km / 230, and pieces are cut so finely that the weight's
   accuracy does not show in the load balance). Worker w
   initially owns a contiguous range of blocks. Pieces are cut from the front of the worker's current block,
   capped at `chunk` trips and at a weight of `chunk` average trips, and guided: at most half of the weight the
   worker still owns, so its run ends in small pieces. A worker that runs out takes the last unstarted block of
   the worker with the most work left; if no block is unstarted it takes the back half of that worker's current
   block. Stealing whole blocks keeps a thief's trips regional.
"""
from __future__ import annotations

import bisect
import math
import os
from collections import deque

SCHEDULES = ("od", "origin", "input")
EARTH_R_KM = 6371.0088
#: Package tiles per origin supercell in `od_order` (module docstring); `OPENNAV_SUPER_TILES` overrides it.
DEFAULT_SUPER_TILES = 256


def default_super_tiles() -> int:
    """`OPENNAV_SUPER_TILES` if set (a positive integer), else `DEFAULT_SUPER_TILES`."""
    value = os.environ.get("OPENNAV_SUPER_TILES", "").strip()
    if not value:
        return DEFAULT_SUPER_TILES
    try:
        n = int(value)
    except ValueError:
        n = 0
    if n < 1:
        raise ValueError(f"OPENNAV_SUPER_TILES must be a positive integer, not {value!r}")
    return n


# ---------------------------------------------------------------------------- keys
def _spread8(x: int) -> int:
    x = (x | (x << 4)) & 0x0F0F
    x = (x | (x << 2)) & 0x3333
    return (x | (x << 1)) & 0x5555


_SPREAD8 = tuple(_spread8(b) for b in range(256))


def _spread32(x: int) -> int:
    """Bits of a 32-bit x moved to the even positions of a 64-bit int (table-driven)."""
    t = _SPREAD8
    return t[x & 255] | (t[(x >> 8) & 255] << 16) | (t[(x >> 16) & 255] << 32) | (t[(x >> 24) & 255] << 48)


def morton_code(lat: float, lon: float) -> int:
    """`opennav.tiles.keys.morton` for one point, in pure Python."""
    top = float(2 ** 32)
    qx = int(min(max(math.floor((lon + 180.0) / 360.0 * top), 0.0), top - 1))
    qy = int(min(max(math.floor((lat + 90.0) / 180.0 * top), 0.0), top - 1))
    return (_spread32(qx) << 1) | _spread32(qy)


def great_circle_km(o, d) -> float:
    p1, p2 = math.radians(o[0]), math.radians(d[0])
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(d[1] - o[1]) / 2) ** 2
    return 2 * EARTH_R_KM * math.asin(min(1.0, math.sqrt(a)))


def trip_weight(o, d) -> float:
    """Estimated relative cost of a trip: 1 + great-circle km / 200 (unparsable rows: 1)."""
    if o is None or d is None:
        return 1.0
    return 1.0 + great_circle_km(o, d) / 200.0


def od_order(points, boundaries=None, super_tiles: int | None = None, cell_bits: int = 8) -> list[int]:
    """Positions 0..n-1 in two-level OD order. `points[i]` is `(origin, destination)` as (lat, lon) pairs, or
    `(None, None)` for a row that cannot be routed (those go last, in input order). `boundaries`: the package's
    tile start codes (sorted Morton codes), or None to group origins by a Morton cell of `cell_bits` bits per
    axis (8: a 256 x 256 grid, cells of 1.4 x 0.7 degrees). `super_tiles`: package tiles per supercell (None:
    `default_super_tiles()`)."""
    # one packed int per trip (cell, destination code, origin tile, index; 64 bits each, compared in that
    # order): ~60 B a trip while sorting, instead of a 4-tuple of ints (~200 B)
    keys, bad = [], []
    shift = 64 - 2 * int(cell_bits)
    per = max(1, int(super_tiles if super_tiles is not None else default_super_tiles()))
    m64 = (1 << 64) - 1
    for i in range(len(points)):
        o, d = points[i]
        if o is None or d is None:
            bad.append(i)
            continue
        oc = morton_code(*o)
        if boundaries is not None:
            ot = bisect.bisect_right(boundaries, oc)
            cell = ot // per
        else:
            ot, cell = oc, oc >> shift
        keys.append((cell << 192) | (morton_code(*d) << 128) | (ot << 64) | i)
    keys.sort()
    out: list[int] = []
    start, flip = 0, False
    for k in range(1, len(keys) + 1):
        if k == len(keys) or keys[k] >> 192 != keys[start] >> 192:
            run = keys[start:k]
            out.extend(x & m64 for x in (reversed(run) if flip else run))
            start, flip = k, not flip
    del keys
    return out + bad


# ---------------------------------------------------------------------------- dispatch
class BlockScheduler:
    """Dynamic, weight-aware hand-out of trip positions to workers, one piece in flight per worker.

    `order`: trip indices in dispatch order; `weights[i]`: estimated cost of trip i (default 1 each).
    `next(w)` returns the next piece (a list of trip indices, contiguous in `order`) for worker w, or None
    when no work is left anywhere."""

    def __init__(self, order: list[int], workers: int, chunk: int = 500, weights=None, blocks: int | None = None):
        self.workers = max(1, int(workers))
        self.chunk = max(1, int(chunk))
        n = len(order)
        self.weights = weights
        w = (lambda i: weights[i]) if weights is not None else (lambda i: 1.0)
        total = sum(w(i) for i in order)
        self.mean_weight = total / n if n else 1.0
        if blocks is None:  # ~16-32 regional blocks at national size; >= 2 per worker; >= ~chunk trips each
            blocks = min(32, max(2 * self.workers, n // max(1, self.chunk)))
        blocks = max(1, min(int(blocks), n)) if n else 0
        # contiguous cuts at equal cumulative weight
        self.blocks: list[deque] = []
        acc, start, k = 0.0, 0, 1
        for pos, i in enumerate(order):
            acc += w(i)
            if k < blocks and acc >= total * k / blocks and pos + 1 < n:
                self.blocks.append(deque(order[start:pos + 1]))
                start, k = pos + 1, k + 1
        if n:
            self.blocks.append(deque(order[start:]))
        self.block_weight = [sum(w(i) for i in b) for b in self.blocks]
        nb = len(self.blocks)
        # worker -> deque of block ids it owns, in order (the first is its current block)
        self.owned = [deque(range(v * nb // self.workers, (v + 1) * nb // self.workers)) for v in range(self.workers)]
        self.log = {v: {"pieces": 0, "stolen": 0, "trips": 0, "stolen_trips": 0, "blocks": len(self.owned[v]),
                        "est_weight": 0.0, "cpu_ms": 0.0} for v in range(self.workers)}
        self._w = w
        self._stolen_blocks: set = set()
        self.guide = 2  # a piece weighs at most 1/guide of what its worker still owns

    def _remaining(self, v: int) -> float:
        return sum(self.block_weight[b] for b in self.owned[v])

    def _steal(self, thief: int) -> bool:
        victim = max(range(self.workers), key=self._remaining)
        if victim == thief or not self.owned[victim]:
            return False
        own = self.owned[victim]
        if len(own) > 1:  # an unstarted block: the far end of the victim's range
            b = own.pop()
        else:              # split the victim's current block: the thief takes its back half by weight
            cur = own[0]   # (trips still in a block are never in flight, so its last trip may go too: a worker
            dq = self.blocks[cur]   # that died without reporting must not strand any)
            if not dq:
                return False
            half, acc, back = self.block_weight[cur] / 2, 0.0, deque()
            keep = 1 if len(dq) > 1 else 0
            while len(dq) > keep and acc < half:
                i = dq.pop()
                acc += self._w(i)
                back.appendleft(i)
            self.block_weight[cur] -= acc
            self.blocks.append(back)
            self.block_weight.append(acc)
            b = len(self.blocks) - 1
        self.owned[thief].append(b)
        self._stolen_blocks.add(b)
        self.log[thief]["blocks"] += 1
        return True

    def next(self, v: int):
        own = self.owned[v]
        while own and not self.blocks[own[0]]:
            own.popleft()
        if not own:
            if not self._steal(v):
                return None
            return self.next(v)
        b = own[0]
        dq = self.blocks[b]
        cap = min(self.chunk * self.mean_weight, max(self.mean_weight, self._remaining(v) / self.guide))
        piece, acc = [], 0.0
        while dq and len(piece) < self.chunk and (not piece or acc + self._w(dq[0]) <= cap):
            i = dq.popleft()
            acc += self._w(i)
            piece.append(i)
        self.block_weight[b] -= acc
        if not dq:
            self.block_weight[b] = 0.0
        rec = self.log[v]
        rec["pieces"] += 1
        rec["trips"] += len(piece)
        rec["est_weight"] += acc
        if b in self._stolen_blocks:
            rec["stolen"] += 1
            rec["stolen_trips"] += len(piece)
        return piece


def plan_pieces(order: list[int], chunk: int, weights=None, workers: int = 1) -> list[list[int]]:
    """A static piece list in dispatch order, for a pool that hands pieces out first come, first served
    (`opennav.tiles.batch`): the same OD order and weight-capped, guided piece sizes as `BlockScheduler`
    run with one owner."""
    s = BlockScheduler(order, 1, chunk, weights, blocks=1)
    s.guide = 2 * max(1, int(workers))
    out = []
    while (p := s.next(0)) is not None:
        out.append(p)
    return out
