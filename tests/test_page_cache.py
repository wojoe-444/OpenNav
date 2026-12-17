"""Page-cache-bounded reads (design 8.3) and origin-tile chunk scheduling (design 9.2). Offline, tiny data."""
from __future__ import annotations

import os
import random
import sys

import numpy as np
import pytest

from opennav.measure.workload import ChunkScheduler, morton_code, order_trips, origin_tile
from opennav.tiles import fileio
from opennav.tiles.keys import morton


def test_bounded_reader_reads_exact_ranges(tmp_path):
    p = tmp_path / "f.bin"
    data = os.urandom(3 * 4096 + 123)
    p.write_bytes(data)
    with fileio.BoundedReader(p) as r:
        assert r.read_at(4000, 300) == data[4000:4300]
        r.seek(5)
        assert r.read(10) == data[5:15] and r.tell() == 15
        assert r.read() == data[15:]
        assert r.read(10) == b""  # end of file
        r.seek(-3, 2)
        assert r.read(100) == data[-3:]
    assert r.closed
    with pytest.raises(ValueError):
        r.read_at(0, 1)
    assert fileio.read_file(p) == data


@pytest.mark.skipif(not fileio.HAVE_FADVISE, reason="posix_fadvise is Linux/BSD only; elsewhere reads are plain")
def test_reads_drop_their_pages_unless_kept(tmp_path, monkeypatch):
    p = tmp_path / "f.bin"
    p.write_bytes(b"x" * 10000)
    before = fileio.STATS["drops"]
    fileio.read_file(p)
    assert fileio.STATS["drops"] == before + 1 and fileio.STATS["drop_errors"] == 0
    monkeypatch.setenv("OPENNAV_FILE_CACHE", "keep")
    assert not fileio.drop_enabled() and "kept" in fileio.policy()
    fileio.read_file(p)
    assert fileio.STATS["drops"] == before + 1


@pytest.mark.skipif(fileio.HAVE_FADVISE, reason="platforms without posix_fadvise")
def test_without_fadvise_the_reader_is_a_documented_no_op(tmp_path):
    assert not fileio.drop_enabled() and fileio.policy().startswith("no-op")
    p = tmp_path / "e.bin"
    p.write_bytes(b"ab")
    r = fileio.BoundedReader(p)
    assert r.read() == b"ab" and not r.drop
    r.close()


def test_morton_code_matches_the_package_partition():
    rng = random.Random(5)
    pts = [(rng.uniform(-89.9, 89.9), rng.uniform(-179.9, 179.9)) for _ in range(500)]
    pts += [(33.7490, -84.3880), (0.0, 0.0), (-90.0, -180.0), (90.0, 180.0)]
    ref = morton([p[0] for p in pts], [p[1] for p in pts])
    assert [morton_code(*p) for p in pts] == [int(v) for v in ref]


def _trips(n, seed=1):
    rng = random.Random(seed)
    out = [(i, f"t{i}", (33.6 + rng.random() * 0.3, -84.5 + rng.random() * 0.3),
            (33.6 + rng.random() * 0.3, -84.5 + rng.random() * 0.3), "2026-11-18T08:15:00-05:00") for i in range(n)]
    out[3] = (3, "bad", None, None, "bad row")
    return out


def test_origin_order_is_by_origin_tile_with_bad_rows_last():
    trips = _trips(50)
    flat = order_trips(trips, "origin")
    assert sorted(t[0] for t in flat) == list(range(50)) and flat[-1][1] == "bad"
    codes = [morton_code(*t[2]) for t in flat[:-1]]
    assert codes == sorted(codes)
    bounds = sorted(morton_code(33.6 + random.Random(k).random() * 0.3, -84.4) for k in range(8))
    tiles = [origin_tile(t, bounds) for t in flat[:-1]]
    assert tiles == sorted(tiles)
    assert origin_tile(flat[-1], bounds) is None
    assert [t[0] for t in order_trips(trips, "input")] == list(range(50))


@pytest.mark.parametrize("workers", [1, 2, 3])
def test_scheduler_hands_out_every_trip_once_in_guided_pieces(workers):
    order = order_trips(_trips(100), "origin")
    s = ChunkScheduler(order, 10, workers, affinity=True)
    seen = []
    # worker 0 is fast: it asks five times as often as the others
    while True:
        got = [s.next(0) for _ in range(5)] + [s.next(w) for w in range(1, workers)]
        got = [g for g in got if g is not None]
        if not got:
            break
        for g in got:
            assert 1 <= len(g) <= 10
            assert [order.index(t) for t in g] == sorted(order.index(t) for t in g)  # pieces stay contiguous
            seen.extend(t[0] for t in g)
    assert sorted(seen) == list(range(100))
    log = s.log
    assert sum(r["trips"] for r in log.values()) == 100
    if workers > 1:
        assert log[0]["stolen"] > 0 and log[0]["trips"] > 100 // workers


def test_guided_pieces_shrink_at_the_end_of_a_run():
    s = ChunkScheduler(order_trips(_trips(50), "origin"), 10, 1, affinity=True)
    sizes = []
    while (p := s.next(0)) is not None:
        sizes.append(len(p))
    assert sizes == [10, 10, 10, 10, 5, 3, 1, 1]


def test_shared_scheduler_is_input_order_in_fixed_pieces():
    s = ChunkScheduler(order_trips(_trips(30), "input"), 10, 2, affinity=False)
    assert [t[0] for t in s.next(1)] == list(range(10)) and [t[0] for t in s.next(0)] == list(range(10, 20))
    assert len(s.next(1)) == 10 and s.next(0) is None and s.log[1]["stolen"] == 0
