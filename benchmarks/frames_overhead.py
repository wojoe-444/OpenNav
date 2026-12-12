#!/usr/bin/env python3
"""Cost of opennav.frames on top of a Matrix (#79): conversion time and table memory per cell. Offline.

Routing is not timed here (see matrix_synthetic.py); this builds a synthetic `Matrix` of the given size
with ~5% failed cells and string row IDs, then times `frames.to_frame` for each installed backend and
reports the resulting table's memory per cell next to the Matrix's own arrays.

    python benchmarks/frames_overhead.py --origins 1000 --destinations 1000
"""
from __future__ import annotations

import argparse
import time
from datetime import datetime, timezone

import numpy as np

from opennav import frames
from opennav.matrix import Matrix, NO_ROAD, UNREACHABLE, _STATUS_DTYPE


def synthetic(n: int, m: int, seed: int = 0) -> Matrix:
    rng = np.random.default_rng(seed)
    dist = rng.uniform(100, 50_000, (n, m))
    dur = dist / rng.uniform(8, 30, (n, m))
    status = np.full((n, m), "ok", dtype=_STATUS_DTYPE)
    bad = rng.random((n, m)) < 0.05
    status[bad] = np.where(rng.random(bad.sum()) < 0.5, UNREACHABLE, NO_ROAD)
    dist[bad] = dur[bad] = np.nan
    errors = {(int(i), int(j)): f"no route found ({status[i, j]})" for i, j in zip(*np.nonzero(bad))}
    pts = [(33.7 + k * 1e-4, -84.4) for k in range(max(n, m))]
    return Matrix(tuple(pts[:n]), tuple(pts[:m]), datetime(2026, 11, 18, 13, tzinfo=timezone.utc),
                  dist, dur, status, errors)


def size(df, backend: str) -> int:
    if backend == "polars":
        return int(df.estimated_size())
    return int(df.memory_usage(deep=True).sum())


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--origins", type=int, default=1000)
    ap.add_argument("--destinations", type=int, default=1000)
    args = ap.parse_args()
    n, m = args.origins, args.destinations
    mat = synthetic(n, m)
    o_ids = [f"origin-{k:06d}" for k in range(n)]
    d_ids = [f"dest-{k:06d}" for k in range(m)]
    base = mat.distance_m.nbytes + mat.duration_s.nbytes + mat.status.nbytes
    cells = n * m
    print(f"{n} x {m} = {cells:,} cells; Matrix arrays {base / cells:.0f} B/cell, "
          f"{len(mat.errors):,} failed cells")
    for backend in ("pandas", "polars"):
        try:
            frames.to_frame(synthetic(2, 2), backend=backend)  # import the library outside the timing
            t = time.perf_counter()
            df = frames.to_frame(mat, backend=backend, origin_ids=o_ids, destination_ids=d_ids)
            secs = time.perf_counter() - t
        except ImportError as e:
            print(f"{backend:8s} skipped: {e}")
            continue
        print(f"{backend:8s} {secs:6.2f} s ({cells / secs / 1e6:.2f} M cells/s), "
              f"table {size(df, backend) / cells:.0f} B/cell (with IDs)")


if __name__ == "__main__":
    main()
