#!/usr/bin/env python3
"""Region.matrix vs one `route_summary` per cell, on a synthetic grid graph (#71). Offline.

Builds an N x N grid of two-way streets (every 4th row and column a faster primary road) in a
temporary directory, wraps it in `opennav.api.Region`, and times:

* the baseline: `route_summary` called once per origin/destination pair (what a loop over
  `Region.route(..., alternatives=False)` costs without guidance), and
* `Region.matrix`, which shares one forward search per distinct origin where provably exact.

It checks every cell of the two for exact equality (relative 1e-12) and reports wall time,
the share of cells answered by the shared search and the peak Python heap (tracemalloc) of a
streamed run. Synthetic only: this is not road data and says nothing about Atlanta or national
throughput.

    python benchmarks/matrix_synthetic.py --grid 30 --origins 40 --destinations 40
"""
from __future__ import annotations

import argparse
import random
import struct
import sys
import tempfile
import time
import tracemalloc
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from opennav.api import Region  # noqa: E402
from opennav.engine import batch_search  # noqa: E402
from opennav.engine.graph import build_graph  # noqa: E402
from opennav.engine.profile import CostModel, Params  # noqa: E402
from opennav.engine.search import Router  # noqa: E402
from opennav.engine.summary import route_summary  # noqa: E402

STEP = 0.004  # degrees between grid nodes (~440 m)


def _wkb(coords):
    return struct.pack("<BII", 1, 2, len(coords)) + b"".join(struct.pack("<dd", x, y) for x, y in coords)


def _seg(id_, a, b, ca, cb, primary):
    return {"id": id_, "names": {"primary": f"Road {id_}"}, "class": "primary" if primary else "residential",
            "subclass": None, "connectors": [{"connector_id": ca, "at": 0}, {"connector_id": cb, "at": 1}],
            "road_flags": None, "access_restrictions": None, "speed_limits": None, "prohibited_transitions": None,
            "routes": None, "destinations": None, "geometry": _wkb([a, b])}


def grid_region(n: int, tmp: Path) -> Region:
    rows = []
    for i in range(n):
        for j in range(n):
            here = (j * STEP, i * STEP)  # (lon, lat)
            if j + 1 < n:
                east = ((j + 1) * STEP, i * STEP)
                rows.append(_seg(f"h{i}_{j}", here, east, f"n{i}_{j}", f"n{i}_{j + 1}", i % 4 == 0))
            if i + 1 < n:
                north = (j * STEP, (i + 1) * STEP)
                rows.append(_seg(f"v{i}_{j}", here, north, f"n{i}_{j}", f"n{i + 1}_{j}", j % 4 == 0))
    path = tmp / "segments.parquet"
    pq.write_table(pa.Table.from_pylist(rows), path)
    g = build_graph(path, log=lambda *_: None)
    model = CostModel(g, Params())
    return Region(SimpleNamespace(graph=g, model=model, router=Router(g, model)), "synthetic-grid")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--grid", type=int, default=30, help="nodes per side")
    ap.add_argument("--origins", type=int, default=40)
    ap.add_argument("--destinations", type=int, default=40)
    ap.add_argument("--chunk-rows", type=int, default=8)
    ap.add_argument("--seed", type=int, default=71)
    a = ap.parse_args(argv)
    rnd = random.Random(a.seed)
    span = (a.grid - 1) * STEP
    pts = lambda k: [(rnd.uniform(0, span), rnd.uniform(0, span)) for _ in range(k)]  # noqa: E731
    origins, dests = pts(a.origins), pts(a.destinations)
    when = datetime(2026, 11, 18, 8, 15, tzinfo=ZoneInfo("America/New_York"))
    with tempfile.TemporaryDirectory() as tmp:
        region = grid_region(a.grid, Path(tmp))
        g = region.engine.graph
        print(f"graph: {g.n_nodes:,} nodes, {g.n_edges:,} edges; matrix {a.origins} x {a.destinations}")

        t0 = time.perf_counter()
        base = np.array([[route_summary(region.engine, o, d, when)[1] for d in dests] for o in origins])
        t_base = time.perf_counter() - t0

        shared = [0]
        real = batch_search.shared_origin_summaries

        def counting(*args):
            got = real(*args)
            shared[0] += sum(x is not None for x in got)
            return got
        batch_search.shared_origin_summaries = counting
        t0 = time.perf_counter()
        m = region.matrix(origins, dests, depart=when, chunk_rows=a.chunk_rows)
        t_mat = time.perf_counter() - t0
        batch_search.shared_origin_summaries = real

        ok = m.ok
        exact = np.allclose(m.duration_s[ok], base[ok], rtol=1e-12, atol=0) and ok.all()
        tracemalloc.start()
        for _ in region.iter_matrix(origins, dests, depart=when, chunk_rows=a.chunk_rows):
            pass
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()

    cells = a.origins * a.destinations
    print(f"per-cell route_summary: {t_base:8.3f} s  ({cells / t_base:9.1f} cells/s)")
    print(f"Region.matrix:          {t_mat:8.3f} s  ({cells / t_mat:9.1f} cells/s)  speedup x{t_base / t_mat:.1f}")
    print(f"cells answered by the shared search: {shared[0]}/{cells}; statuses {m.counts()}")
    print(f"exact parity with route_summary on every cell: {exact}")
    print(f"peak traced Python heap while streaming (chunk_rows={a.chunk_rows}): {peak / 1e6:.2f} MB")
    return 0 if exact else 1


if __name__ == "__main__":
    sys.exit(main())
