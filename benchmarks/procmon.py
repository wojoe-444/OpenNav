"""Run a command and measure it: wall time, peak memory of the whole process tree, peak bytes of watched
directories, and the lowest free disk seen. Aborts the run (kills the tree) if free disk falls below a floor.

    python -m benchmarks.procmon --out run.json --watch OUT --watch OUT.work --min-free-gb 12 -- CMD ARGS...

Memory is the sum of resident set sizes (Windows: working sets) over the process and all descendants,
sampled every `--interval` seconds. Working sets count shared DLL pages once per process, so the sum
overstates real use; it is a proxy, not a cgroup figure (docs/national-tiles.md 8.2). The JSON also keeps
each process's own peak working set as reported by the OS (`peak_wset` on Windows), which is exact per
process but is not summed at the same instant, and its peak private commit (`peak_pagefile`), which
excludes mapped file pages; the sum of per-process private peaks is an upper bound on peak private memory.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import psutil


def dir_bytes(p: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(p):
        for f in files:
            try:
                total += os.stat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def run(cmd: list[str], watch: list[str], interval: float, disk_every: float, min_free_gb: float,
        env: dict | None = None, log=None) -> dict:
    t0 = time.perf_counter()
    proc = subprocess.Popen(cmd, env=env, stdout=log, stderr=subprocess.STDOUT if log else None)
    root = psutil.Process(proc.pid)
    drive = str(Path(watch[0]).anchor) if watch else os.getcwd()
    peak_sum, peak_sum_t, peak_n = 0, 0.0, 0
    per_proc: dict[int, dict] = {}
    peak_disk, peak_disk_t, min_free = 0, 0.0, shutil.disk_usage(drive).free
    last_disk = -1e9
    aborted = None
    cpu_seen: dict[int, float] = {}
    while proc.poll() is None:
        try:
            procs = [root] + root.children(recursive=True)
        except psutil.Error:
            procs = []
        s = 0
        for p in procs:
            try:
                mi = p.memory_info()
                s += mi.rss
                d = per_proc.setdefault(p.pid, {"name": p.name(), "peak_rss": 0})
                d["peak_rss"] = max(d["peak_rss"], mi.rss)
                if hasattr(mi, "peak_wset"):
                    d["peak_wset"] = mi.peak_wset
                    d["peak_private"] = mi.peak_pagefile      # peak private commit (excludes mapped files)
                ct = p.cpu_times()
                cpu_seen[p.pid] = ct.user + ct.system
            except psutil.Error:
                pass
        now = time.perf_counter() - t0
        if s > peak_sum:
            peak_sum, peak_sum_t, peak_n = s, now, len(procs)
        if now - last_disk >= disk_every:
            last_disk = now
            db = sum(dir_bytes(Path(w)) for w in watch if Path(w).exists())
            if db > peak_disk:
                peak_disk, peak_disk_t = db, now
            free = shutil.disk_usage(drive).free
            min_free = min(min_free, free)
            if free < min_free_gb * 1e9:
                aborted = f"free disk {free / 1e9:.2f} GB < floor {min_free_gb} GB"
                for p in reversed(procs):
                    try:
                        p.kill()
                    except psutil.Error:
                        pass
                break
        time.sleep(interval)
    rc = proc.wait()
    wall = time.perf_counter() - t0
    end_disk = sum(dir_bytes(Path(w)) for w in watch if Path(w).exists())
    return {"cmd": cmd, "returncode": rc, "aborted": aborted, "wall_s": round(wall, 2),
            "peak_tree_rss_mb": round(peak_sum / 1e6, 1), "peak_tree_rss_at_s": round(peak_sum_t, 1),
            "processes_at_peak": peak_n,
            "max_single_process_peak_wset_mb": round(max([d.get("peak_wset", d["peak_rss"])
                                                           for d in per_proc.values()] or [0]) / 1e6, 1),
            "max_single_process_peak_private_mb": round(max([d.get("peak_private", 0)
                                                             for d in per_proc.values()] or [0]) / 1e6, 1),
            "sum_process_peak_private_mb": round(sum(d.get("peak_private", 0) for d in per_proc.values()) / 1e6, 1),
            "cpu_s_observed": round(sum(cpu_seen.values()), 1),
            "peak_watched_bytes": peak_disk, "peak_watched_at_s": round(peak_disk_t, 1),
            "end_watched_bytes": end_disk, "min_free_disk_gb": round(min_free / 1e9, 2),
            "interval_s": interval, "disk_every_s": disk_every,
            "per_process": {str(k): v for k, v in per_proc.items()}}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m benchmarks.procmon")
    ap.add_argument("--out", required=True)
    ap.add_argument("--watch", action="append", default=[])
    ap.add_argument("--interval", type=float, default=0.25)
    ap.add_argument("--disk-every", type=float, default=5.0)
    ap.add_argument("--min-free-gb", type=float, default=12.0)
    ap.add_argument("--log", default=None, help="file for the child's stdout+stderr")
    ap.add_argument("cmd", nargs=argparse.REMAINDER)
    a = ap.parse_args(argv)
    cmd = a.cmd[1:] if a.cmd and a.cmd[0] == "--" else a.cmd
    if not cmd:
        ap.error("no command")
    log = open(a.log, "w", buffering=1) if a.log else None
    try:
        r = run(cmd, a.watch, a.interval, a.disk_every, a.min_free_gb, log=log)
    finally:
        if log:
            log.close()
    Path(a.out).write_text(json.dumps(r, indent=1))
    print(json.dumps({k: v for k, v in r.items() if k != "per_process"}, indent=1))
    return 0 if r["returncode"] == 0 and not r["aborted"] else 1


if __name__ == "__main__":
    sys.exit(main())
