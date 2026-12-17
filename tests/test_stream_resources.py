"""Resource bounds of the streaming tile builder (opennav/tiles/stream.py) that do not change its output.

* Open files: stages that merge one column over every row batch (edge-key and node-key uniqueness, Morton
  plan, medians) read the spill files one at a time. A national build has thousands of row batches, and on
  Linux each mmapped spill held two descriptors (Python's mmap keeps a dup of the file's), so opening all of
  them at once failed under the default `ulimit -n` of 1024.
* Disk: edge spills are partitioned by tile-group range and each partition is deleted once its groups'
  tiles are written; per-batch piece-end routing data is deleted after stage 3.
* Speed: `haversine` runs once per row batch, and mostly-null nested columns convert only their valid rows.
  Both must give the same values, bit for bit, as the per-row oracle code.
"""
from __future__ import annotations

import math
import os
import random
import sys
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from opennav.engine import graph as G
from opennav.engine.profile import Params
from opennav.tiles import build_tiles_from_parquet
from opennav.tiles import stream as S

sys.path.insert(0, str(Path(__file__).parent))
from test_stream_build import rich_rows, same_package  # noqa: E402
from test_tiles import write_parquet  # noqa: E402

Q = lambda *a: None  # noqa: E731
MANY = {"batch_rows": 1, "H": 3, "C": 2, "group_edges": 9, "chunk": 7}       # one row per batch


def _oracle(tmp_path, rows, name):
    pqt = write_parquet(rows, tmp_path / f"{name}.parquet")
    ref = tmp_path / f"{name}-oracle"
    build_tiles_from_parquet(pqt, ref, params=Params(), data_version="t", log=Q, tile_target_edges=10)
    return pqt, ref


def test_spill_files_are_opened_one_at_a_time(tmp_path, monkeypatch):
    """A many-batch build never holds more than a couple of spill files open, whatever the batch count (the
    merges used to open every batch's spill at once), and the package is still the oracle's."""
    rows = rich_rows(random.Random(31), n=150)
    pqt, ref = _oracle(tmp_path, rows, "many")
    live, peak = [0], [0]
    real_init, real_close = S._Spill.__init__, S._Spill.close

    def init(self, path):
        real_init(self, path)
        live[0] += 1
        peak[0] = max(peak[0], live[0])

    def close(self):
        live[0] -= 1
        real_close(self)
    monkeypatch.setattr(S._Spill, "__init__", init)
    monkeypatch.setattr(S._Spill, "close", close)
    m = S.build_tiles_streaming(pqt, tmp_path / "many", params=Params(), data_version="t", log=Q, workers=1,
                                tuning=MANY, tile_target_edges=10)
    assert m["build_stats"]["batches"] >= 140
    assert live[0] == 0 and peak[0] <= 2, peak[0]
    assert same_package(ref, tmp_path / "many")


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="RLIMIT_NOFILE and /proc/self/fd: Linux")
def test_many_batches_build_under_a_low_descriptor_limit(tmp_path):
    """The Linux failure itself: ~200 row batches under a soft `ulimit -n` far below 2 descriptors per batch."""
    import resource
    rows = rich_rows(random.Random(32), n=200)
    pqt, ref = _oracle(tmp_path, rows, "fd")
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    limit = len(os.listdir("/proc/self/fd")) + 40
    assert limit < 2 * 190                                   # what holding every batch's spill would need
    resource.setrlimit(resource.RLIMIT_NOFILE, (limit, hard))
    try:
        m = S.build_tiles_streaming(pqt, tmp_path / "fd", params=Params(), data_version="t", log=Q, workers=1,
                                    tuning=MANY, tile_target_edges=10)
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
    assert m["build_stats"]["batches"] >= 190
    assert same_package(ref, tmp_path / "fd")


def test_edge_partitions_are_freed_as_tile_groups_finish(tmp_path, monkeypatch):
    """Stage 5 deletes each edge-spill partition once its last tile group is written (before later groups),
    and the package does not depend on the partition count."""
    rows = rich_rows(random.Random(33), n=120)
    pqt, ref = _oracle(tmp_path, rows, "parts")
    events = []
    real_write, real_rmtree = S._tile_write, S.shutil.rmtree

    def write(job):
        events.append(("write", job[0]))
        return real_write(job)

    def rmtree(path, *a, **k):
        p = Path(path)
        if p.parent.name == "edges":
            events.append(("rm", p.name))
        return real_rmtree(path, *a, **k)
    monkeypatch.setattr(S, "_tile_write", write)
    monkeypatch.setattr(S.shutil, "rmtree", rmtree)
    tuning = {"batch_rows": 9, "H": 3, "C": 2, "group_edges": 9, "chunk": 7, "parts": 3}
    m = S.build_tiles_streaming(pqt, tmp_path / "p3", params=Params(), data_version="t", log=Q, workers=1,
                                tuning=tuning, tile_target_edges=10)
    groups = m["build_stats"]["groups"]
    assert groups >= 9
    removed = [e[1] for e in events if e[0] == "rm"]
    assert removed == ["p000", "p001", "p002"]
    first_rm = events.index(("rm", "p000"))
    assert ("write", groups - 1) in events[first_rm:]       # freed while later groups were still to come
    assert m["build_stats"]["work_dir_bytes"]["peak_in_tiles"] > 0
    assert same_package(ref, tmp_path / "p3")
    monkeypatch.undo()
    S.build_tiles_streaming(pqt, tmp_path / "p1", params=Params(), data_version="t", log=Q, workers=1,
                            tuning={**tuning, "parts": 1}, tile_target_edges=10)
    assert same_package(ref, tmp_path / "p1")


def test_pair_haversine_is_bit_identical_to_per_line_calls():
    """One haversine call over a batch's lines laid end to end gives every line's step lengths, and each
    piece's `.sum()`, bit for bit as the oracle's per-line call (`engine.graph.build_graph`)."""
    rng = np.random.default_rng(7)
    lines = []
    for _ in range(4000):
        n = int(rng.choice([2, 2, 2, 3, 4, 5, 9, 17, 40]))
        lon0, lat0 = rng.uniform(-125, -67), rng.uniform(25, 49)
        steps = rng.normal(0, rng.choice([1e-6, 1e-4, 3e-3]), size=(n, 2))
        xy = np.c_[lon0 + np.cumsum(steps[:, 0]), lat0 + np.cumsum(steps[:, 1])]
        if rng.random() < 0.1:
            xy[1] = xy[0]                                    # a zero-length step
        lines.append(xy)
    hv = S._pair_haversine(lines)
    s0 = 0
    for xy in lines:
        ref = G.haversine(xy[:-1, 1], xy[:-1, 0], xy[1:, 1], xy[1:, 0])
        got = hv[s0:s0 + len(xy) - 1]
        assert got.tobytes() == ref.tobytes()
        assert float(got.sum()).hex() == float(ref.sum()).hex()
        s0 += len(xy)
    assert S._pair_haversine([]).shape == (0,)


def _same(a, b) -> bool:
    if type(a) is not type(b):
        return False
    if isinstance(a, float):
        return a.hex() == b.hex() or (math.isnan(a) and math.isnan(b))
    if isinstance(a, dict):
        return list(a) == list(b) and all(_same(a[k], b[k]) for k in a)
    if isinstance(a, (list, tuple)):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b))
    return a == b


@pytest.mark.parametrize("batch_rows", [1, 3, 7, 1000])
def test_batch_columns_equal_to_pylist(tmp_path, batch_rows):
    """The sparse and per-field conversions give the same Python objects as `to_pylist`, on sliced batches,
    with nulls, all-null and no-null nested columns and a bbox struct."""
    rows = rich_rows(random.Random(34), n=60)
    rng = random.Random(1)
    for r in rows:
        r["bbox"] = {"xmin": rng.uniform(-1, 0), "xmax": rng.uniform(0, 1), "ymin": rng.uniform(32, 33),
                     "ymax": rng.uniform(33, 34)}
        r["routes"] = None                                      # an all-null nested column
    pqt = write_parquet(rows, tmp_path / "c.parquet")
    cols = ["id", "class", "subclass", "road_flags", "access_restrictions", "speed_limits",
            "prohibited_transitions", "routes", "geometry", "bbox"]
    pf = pq.ParquetFile(pqt)
    n = 0
    for b in pf.iter_batches(batch_size=batch_rows, columns=cols + ["connectors", "names"]):
        got = S._batch_columns(b)
        for c in cols:
            assert _same(b.column(c).to_pylist(), got[c]), c
        n += b.num_rows
    assert n == len(rows)
    # a null field inside a non-null bbox falls back to to_pylist (None, not NaN)
    t = pa.table({"bbox": pa.array([{"xmin": 1.0, "xmax": None, "ymin": 0.5, "ymax": 2.0}],
                                   type=pa.struct([(k, pa.float64()) for k in ("xmin", "xmax", "ymin", "ymax")]))})
    got = S._batch_columns(t.to_batches()[0].append_column("connectors", pa.array(
        [[{"connector_id": "a", "at": 0.0}]], type=pa.list_(pa.struct([("connector_id", pa.string()),
                                                                       ("at", pa.float64())])))))
    assert got["bbox"] == [{"xmin": 1.0, "xmax": None, "ymin": 0.5, "ymax": 2.0}]


def test_kth_equals_numpy_order_statistics(tmp_path):
    """The batched bisection returns exactly the k-th smallest of the union of the files' sorted columns."""
    rng = np.random.default_rng(5)
    files, allv = [], []
    for i in range(6):
        v = np.sort(np.round(rng.normal(33.8, 0.2, size=int(rng.integers(0, 50))), 4))   # ties included
        f = tmp_path / f"k{i}.sp"
        S._write(f, {"lat": v})
        files.append(f)
        allv.append(v)
    u = np.sort(np.concatenate(allv))
    for k in (0, 1, len(u) // 2, len(u) - 1):
        assert S._kth(files, "lat", k) == float(u[k])
    med, n = S._median(files, "lat")
    assert n == len(u) and med == float(np.median(u))
