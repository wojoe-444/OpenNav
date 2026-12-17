"""Page-cache-bounded reads (design 8.3) and origin-tile chunk scheduling (design 9.2). Offline, tiny data."""
from __future__ import annotations

import os
import random
import sys

import numpy as np
import pytest

from opennav.measure.workload import ChunkScheduler, make_chunks, morton_code, origin_tile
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


def test_origin_chunks_are_sorted_by_origin_tile_with_bad_rows_last():
    trips = _trips(50)
    chunks = make_chunks(trips, 7, "origin")
    flat = [t for c in chunks for t in c]
    assert sorted(t[0] for t in flat) == list(range(50)) and flat[-1][1] == "bad"
    codes = [morton_code(*t[2]) for t in flat[:-1]]
    assert codes == sorted(codes)
    bounds = sorted(morton_code(33.6 + random.Random(k).random() * 0.3, -84.4) for k in range(8))
    tiles = [origin_tile(t, bounds) for t in flat[:-1]]
    assert tiles == sorted(tiles)
    assert origin_tile(flat[-1], bounds) is None
    assert [t[0] for c in make_chunks(trips, 7, "input") for t in c] == list(range(50))


@pytest.mark.parametrize("workers", [1, 2, 3])
def test_scheduler_hands_out_every_chunk_once_and_steals_from_the_far_end(workers):
    chunks = make_chunks(_trips(100), 10, "origin")
    s = ChunkScheduler(chunks, workers, affinity=True)
    seen = []
    # worker 0 is fast: it asks five times as often as the others
    while True:
        got = [s.next(0) for _ in range(5)] + [s.next(w) for w in range(1, workers)]
        got = [g for g in got if g is not None]
        if not got:
            break
        seen.extend(id(g) for g in got)
    assert sorted(seen) == sorted(id(c) for c in chunks)
    log = s.log
    assert sum(r["chunks"] for r in log.values()) == len(chunks)
    assert sum(r["trips"] for r in log.values()) == 100
    if workers > 1:
        assert log[0]["stolen"] > 0 and log[0]["chunks"] > len(chunks) // workers


def test_shared_scheduler_is_input_order():
    chunks = make_chunks(_trips(30), 10, "input")
    s = ChunkScheduler(chunks, 2, affinity=False)
    assert s.next(1) is chunks[0] and s.next(0) is chunks[1] and s.next(1) is chunks[2] and s.next(0) is None
    assert s.log[1]["stolen"] == 0
