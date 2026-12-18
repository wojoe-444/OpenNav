"""Push files out of the OS file cache by reading other, larger files, for a "cold" run on a host where the cache
cannot be dropped (Windows without admin rights: no standby-list purge; Linux uses `drop_caches` instead).

    python -m benchmarks.national.evict --min-gb 48 FILE_OR_DIR ...

Reads the given files sequentially in 8 MiB blocks until at least `--min-gb` GB were read (cycling through them),
then prints a JSON line with the bytes read, the wall time and the host's physical disk read counters before and
after (psutil `disk_io_counters`, all disks). Read more than the RAM size so that the standby list turns over; this
is a best effort, not a guarantee: the cache manager decides what it keeps. Pair it with `diskio` snapshots around
the run to see how much was physically read.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

import psutil


def _files(paths):
    for p in map(Path, paths):
        if p.is_dir():
            for root, _d, fs in os.walk(p):
                for f in sorted(fs):
                    yield Path(root) / f
        elif p.is_file():
            yield p


def disk_snapshot() -> dict:
    c = psutil.disk_io_counters()
    return {"read_bytes": c.read_bytes, "read_count": c.read_count, "write_bytes": c.write_bytes, "t": time.time()}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m benchmarks.national.evict")
    ap.add_argument("paths", nargs="*")
    ap.add_argument("--min-gb", type=float, default=48.0)
    ap.add_argument("--snapshot", action="store_true", help="only print the disk counters")
    a = ap.parse_args(argv)
    if a.snapshot:
        print(json.dumps(disk_snapshot()))
        return 0
    files = list(_files(a.paths))
    if not files:
        print("no files", file=sys.stderr)
        return 2
    want, done, t0, before = int(a.min_gb * 1e9), 0, time.perf_counter(), disk_snapshot()
    buf = bytearray(8 << 20)
    while done < want:
        for f in files:
            with open(f, "rb", buffering=0) as fh:
                while (n := fh.readinto(buf)):
                    done += n
            if done >= want:
                break
    print(json.dumps({"read_bytes": done, "wall_s": round(time.perf_counter() - t0, 1), "files": len(files),
                      "disk_before": before, "disk_after": disk_snapshot()}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
