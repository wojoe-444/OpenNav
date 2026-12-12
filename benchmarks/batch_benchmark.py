#!/usr/bin/env python3
"""End-to-end acceptance harness for `opennav batch INPUT OUTPUT` (issue #54, part of #52).

Times a whole batch command (process startup, input, snapping, routing, output), validates the
output CSV by streaming it against the input CSV, and reports hardware, throughput and, on Linux
cgroup v2, whether the 2 CPU / 1,000,000,000 byte / no-swap limits were actually enforced.

Standard library only. Memory use of the harness itself is O(1) in the row count.

    python benchmarks/batch_benchmark.py --synthetic --rows 2000          # portable smoke test
    python benchmarks/batch_benchmark.py --command "opennav batch {input} {output}" \
        --input trips.csv --data-dir data/

The verdict is NOT CERTIFIED unless every acceptance condition was measured and met, the command
is a recognised real OpenNav entry point (never the synthetic stand-in), and the *successful* routes
span the whole Lower 48 (a metro-only run reports `numbers_met` and scope "metro", not `certified`).
See benchmarks/README.md for the Linux enforcement recipe and the exact invocations.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import platform
import random
import re
import shlex
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from dataclasses import asdict, dataclass, field
from pathlib import Path

INPUT_HEADER = ["id", "origin_lat", "origin_lon", "destination_lat", "destination_lon", "departure"]
OUTPUT_HEADER = ["id", "distance_m", "duration_s", "error"]

TARGET_ROWS = 100_000
TARGET_SECONDS = 3600.0
TARGET_MEMORY_BYTES = 1_000_000_000
TARGET_CPUS = 2
MAX_PROBLEMS = 20  # problems recorded verbatim; the rest are only counted
DEFAULT_TIMEOUT_SECONDS = TARGET_SECONDS + 60  # a run this long has failed anyway; stop it
DISTINCT_TRACK_CAP = 500_000  # distinct-trip hashes kept (a few tens of MB); beyond it the count is a lower bound
MAX_ERROR_KINDS = 30          # distinct normalised error messages reported
# A real road route cannot be much shorter than the straight line between the endpoints (snapping
# moves each endpoint by up to a few hundred metres) nor faster than a car.
SNAP_ALLOWANCE_M = 2_000.0
SNAP_ALLOWANCE_FRACTION = 0.02
MAX_SPEED_MS = 90.0  # 324 km/h
# Evidence scope, measured on the endpoints of SUCCESSFUL routes only (degrees).
METRO_MAX_SPAN_DEG = 1.5
NATIONAL_MIN_LAT_SPAN_DEG = 10.0
NATIONAL_MIN_LON_SPAN_DEG = 20.0
NATIONAL_MIN_CELLS = 50  # distinct 1 degree cells holding a successful endpoint
KINDS_REAL = ("opennav-cli", "opennav-native-metro")

# Rough Lower 48 box and a few metro/long-haul anchors so synthetic trips are scattered,
# regional and long distance rather than all in one city.
LOWER48_BOX = (24.5, 49.0, -124.8, -66.9)  # lat_min, lat_max, lon_min, lon_max
METROS = [(33.75, -84.39), (40.71, -74.01), (34.05, -118.24), (41.88, -87.63), (29.76, -95.37),
          (47.61, -122.33), (39.74, -104.99), (25.76, -80.19)]


# ---------------------------------------------------------------- synthetic input

def _valid_coord(lat: float, lon: float) -> bool:
    return math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180


def generate_input(path: Path, rows: int, seed: int = 1, invalid_fraction: float = 0.0) -> None:
    """Write a deterministic synthetic input CSV, streaming. Mix of short, regional and long trips."""
    rng = random.Random(seed)
    lat0, lat1, lon0, lon1 = LOWER48_BOX
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(INPUT_HEADER)
        for i in range(rows):
            kind = i % 3
            if kind == 0:  # long distance, anywhere
                o = (rng.uniform(lat0, lat1), rng.uniform(lon0, lon1))
                d = (rng.uniform(lat0, lat1), rng.uniform(lon0, lon1))
            else:  # within ~0.1 (local) or ~2 degrees (regional) of a metro
                spread = 0.1 if kind == 1 else 2.0
                lat, lon = rng.choice(METROS)
                o = (lat + rng.uniform(-spread, spread), lon + rng.uniform(-spread, spread))
                d = (lat + rng.uniform(-spread, spread), lon + rng.uniform(-spread, spread))
            row = [f"t{i}", f"{o[0]:.6f}", f"{o[1]:.6f}", f"{d[0]:.6f}", f"{d[1]:.6f}",
                   f"2026-11-{11 + i % 7:02d}T{(i * 7) % 24:02d}:{(i * 13) % 60:02d}:00-05:00"]
            if invalid_fraction and rng.random() < invalid_fraction:
                row[1] = "95.000000"  # latitude out of range: must come back as an error row
            w.writerow(row)


# ---------------------------------------------------------------- streaming validation

@dataclass
class Validation:
    input_rows: int = 0
    output_rows: int = 0
    successes: int = 0          # error empty, plausible, finite non-negative distance_m and duration_s
    distinct_successes: int = 0  # successes with a distinct (origin, destination, departure); lower bound past the cap
    errors: int = 0             # error column non-empty; never counted as routes
    expected_errors: int = 0    # errors on rows whose input was invalid
    unexpected_errors: int = 0  # errors on rows with valid input
    implausible: int = 0        # "successes" shorter than the straight line, zero-time, or faster than a car
    error_kinds: dict = field(default_factory=dict)  # normalised error text -> count (capped)
    success_bbox: list | None = None   # lat_min, lat_max, lon_min, lon_max over successful endpoints
    success_cells: int = 0             # distinct 1 degree cells holding a successful endpoint
    max_success_km: float = 0.0        # longest straight-line distance among successes
    scope: str = "none"                # none | metro | regional | national (successes only)
    problem_count: int = 0
    problems: list[str] = field(default_factory=list)

    def problem(self, msg: str) -> None:
        self.problem_count += 1
        if len(self.problems) < MAX_PROBLEMS:
            self.problems.append(msg)

    @property
    def structurally_ok(self) -> bool:
        return self.problem_count == 0 and self.input_rows == self.output_rows


def _valid_departure(text: str) -> bool:
    """Same rule as `opennav batch`: ISO 8601 date-time that carries a UTC offset."""
    s = text.strip()
    if s[-1:] in ("z", "Z"):
        s = s[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(s).utcoffset() is not None
    except ValueError:
        return False


def _input_is_valid(row: list[str]) -> bool:
    if len(row) != len(INPUT_HEADER):
        return False
    try:
        c = [float(x) for x in row[1:5]]
    except ValueError:
        return False
    return _valid_coord(c[0], c[1]) and _valid_coord(c[2], c[3]) and _valid_departure(row[5])


def _finite_nonneg(text: str) -> bool:
    try:
        v = float(text)
    except ValueError:
        return False
    return math.isfinite(v) and v >= 0


def haversine_m(la1: float, lo1: float, la2: float, lo2: float) -> float:
    p1, p2 = math.radians(la1), math.radians(la2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lo2 - lo1) / 2) ** 2
    return 2 * 6_371_008.8 * math.asin(math.sqrt(a))


def implausibility(dist: float, dur: float, straight_m: float) -> str | None:
    """Why a finite non-negative result cannot be a real road route, or None."""
    if dist < straight_m - max(SNAP_ALLOWANCE_M, SNAP_ALLOWANCE_FRACTION * straight_m):
        return f"distance {dist:.0f} m is shorter than the {straight_m:.0f} m straight line"
    if dur <= 0:
        return None if dist <= 1 else f"distance {dist:.0f} m in {dur:g} s"
    if dist / dur > MAX_SPEED_MS:
        return f"implied speed {dist / dur:.0f} m/s exceeds {MAX_SPEED_MS:.0f} m/s"
    return None


def classify_scope(bbox: list | None, cells: int) -> str:
    """none/metro/regional/national from where the SUCCESSFUL routes' endpoints are."""
    if bbox is None:
        return "none"
    lat_span, lon_span = bbox[1] - bbox[0], bbox[3] - bbox[2]
    if lat_span <= METRO_MAX_SPAN_DEG and lon_span <= METRO_MAX_SPAN_DEG:
        return "metro"
    if lat_span >= NATIONAL_MIN_LAT_SPAN_DEG and lon_span >= NATIONAL_MIN_LON_SPAN_DEG \
            and cells >= NATIONAL_MIN_CELLS:
        return "national"
    return "regional"


_NUM = re.compile(r"[-+]?\d[\d.,]*(?:[eE][-+]?\d+)?")


def _error_kind(text: str) -> str:
    return _NUM.sub("#", " ".join(text.split()))[:80]


def _read_input_rows(fi):
    """Input records the way `opennav batch` sees them: blank lines are skipped."""
    for row in csv.reader(fi):
        if row:
            yield row


def validate_output(input_path: Path, output_path: Path) -> Validation:
    """Stream both files in lockstep. Output row i must carry input row i's id, in order."""
    v = Validation()
    seen: set[int] = set()
    bbox: list | None = None
    cells: set[tuple[int, int]] = set()
    with open(input_path, newline="", encoding="utf-8-sig") as fi, \
            open(output_path, newline="", encoding="utf-8") as fo:
        ri, ro = _read_input_rows(fi), csv.reader(fo)
        if next(ri, None) != INPUT_HEADER:
            v.problem(f"input header is not {','.join(INPUT_HEADER)}")
        if next(ro, None) != OUTPUT_HEADER:
            v.problem(f"output header is not {','.join(OUTPUT_HEADER)}")
            return v
        done_in = done_out = False
        while not (done_in and done_out):
            a, b = next(ri, None), next(ro, None)
            if a is None:
                done_in = True
            else:
                v.input_rows += 1
            if b is None:
                done_out = True
            else:
                v.output_rows += 1
            if a is None or b is None:
                if a is None and b is None:
                    break
                v.problem(f"row {v.input_rows + v.output_rows}: "
                          f"{'output has extra rows' if a is None else 'output is missing rows'}")
                # keep counting the longer file without per-row checks
                for _ in ri:
                    v.input_rows += 1
                for _ in ro:
                    v.output_rows += 1
                break
            n = v.output_rows
            if len(b) != len(OUTPUT_HEADER):
                v.problem(f"row {n}: expected {len(OUTPUT_HEADER)} columns, got {len(b)}")
                continue
            if b[0] != a[0]:
                v.problem(f"row {n}: id {b[0]!r} does not match input id {a[0]!r}")
                continue
            valid_in = _input_is_valid(a)
            dist, dur, err = b[1], b[2], b[3]
            if err:
                v.errors += 1
                if valid_in:
                    v.unexpected_errors += 1
                else:
                    v.expected_errors += 1
                if len(v.error_kinds) < MAX_ERROR_KINDS or _error_kind(err) in v.error_kinds:
                    k = _error_kind(err)
                else:
                    k = "(other)"
                v.error_kinds[k] = v.error_kinds.get(k, 0) + 1
                if dist or dur:
                    v.problem(f"row {n} (id {b[0]}): error row also carries distance/duration")
            elif not valid_in:
                v.problem(f"row {n} (id {b[0]}): invalid input returned a result instead of an error")
            elif _finite_nonneg(dist) and _finite_nonneg(dur):
                la1, lo1, la2, lo2 = (float(x) for x in a[1:5])
                straight = haversine_m(la1, lo1, la2, lo2)
                why = implausibility(float(dist), float(dur), straight)
                if why:
                    v.implausible += 1
                    v.problem(f"row {n} (id {b[0]}): implausible result, {why}")
                    continue
                v.successes += 1
                if len(seen) < DISTINCT_TRACK_CAP:
                    seen.add(hash(tuple(x.strip() for x in a[1:6])))
                v.max_success_km = max(v.max_success_km, straight / 1000)
                lo_la, hi_la = min(la1, la2), max(la1, la2)
                lo_lo, hi_lo = min(lo1, lo2), max(lo1, lo2)
                if bbox is None:
                    bbox = [lo_la, hi_la, lo_lo, hi_lo]
                else:
                    bbox = [min(bbox[0], lo_la), max(bbox[1], hi_la), min(bbox[2], lo_lo), max(bbox[3], hi_lo)]
                cells.add((math.floor(la1), math.floor(lo1)))
                cells.add((math.floor(la2), math.floor(lo2)))
            else:
                v.problem(f"row {n} (id {b[0]}): non-finite or missing distance_m/duration_s "
                          f"({dist!r}, {dur!r}) with no error")
    v.distinct_successes = len(seen)  # a lower bound once DISTINCT_TRACK_CAP is reached
    v.success_bbox = None if bbox is None else [round(x, 4) for x in bbox]
    v.success_cells = len(cells)
    v.scope = classify_scope(bbox, len(cells))
    return v


# ---------------------------------------------------------------- environment / hardware

def _read(path: str) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return None


def hardware_report() -> dict:
    info: dict = {"platform": platform.platform(), "machine": platform.machine(),
                  "python": platform.python_version(), "logical_cpus": os.cpu_count()}
    if hasattr(os, "sched_getaffinity"):
        info["usable_cpus"] = len(os.sched_getaffinity(0))
    cpuinfo = _read("/proc/cpuinfo")
    if cpuinfo:
        for line in cpuinfo.splitlines():
            if line.startswith("model name"):
                info["cpu_model"] = line.split(":", 1)[1].strip()
                break
    else:
        info["cpu_model"] = platform.processor() or None
    meminfo = _read("/proc/meminfo")
    if meminfo:
        for line in meminfo.splitlines():
            if line.startswith(("MemTotal", "SwapTotal")):
                key, val = line.split(":", 1)
                info[key.lower() + "_kb"] = int(val.split()[0])
    return info


def dir_size_bytes(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def _cgroup_dir() -> Path | None:
    """The cgroup v2 directory this process runs in, or None."""
    line = _read("/proc/self/cgroup")
    if not line or not Path("/sys/fs/cgroup/cgroup.controllers").exists():
        return None
    for entry in line.splitlines():
        if entry.startswith("0::"):
            return Path("/sys/fs/cgroup") / entry[3:].lstrip("/")
    return None


def _cpu_limit(cpu_max: str | None) -> float | None:
    if not cpu_max:
        return None
    quota, _, period = cpu_max.partition(" ")
    if quota == "max" or not period.strip().isdigit() or not quota.isdigit() or int(period) == 0:
        return None
    return int(quota) / int(period)


def _cpuset_count(text: str | None) -> int | None:
    """Number of CPUs in a cpuset list such as '0-1,4'; None when unreadable or empty."""
    if not text:
        return None
    total = 0
    try:
        for part in text.split(","):
            lo, _, hi = part.partition("-")
            total += int(hi or lo) - int(lo) + 1
    except ValueError:
        return None
    return total or None


def _kv(cg: Path, name: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for line in (_read(str(cg / name)) or "").splitlines():
        k, _, val = line.partition(" ")
        if val.strip().isdigit():
            out[k] = int(val)
    return out


def cgroup_snapshot(cg: Path | None = None) -> dict:
    """Limits and counters of the cgroup we run in; every missing value is None, never guessed."""
    cg = cg or _cgroup_dir()
    if cg is None:
        return {"available": False}

    def num(name: str) -> int | None:
        t = _read(str(cg / name))
        return int(t) if t and t.isdigit() else None

    cpu_stat = _kv(cg, "cpu.stat")
    return {"available": True, "path": str(cg), "memory_max": _read(str(cg / "memory.max")),
            "memory_swap_max": _read(str(cg / "memory.swap.max")), "cpu_max": _read(str(cg / "cpu.max")),
            "cpuset_cpus": _read(str(cg / "cpuset.cpus.effective")),
            "memory_peak": num("memory.peak"), "memory_current": num("memory.current"),
            "memory_swap_current": num("memory.swap.current"),
            "cpu_usage_usec": cpu_stat.get("usage_usec"), "cpu_throttled": cpu_stat.get("nr_throttled"),
            "events": _kv(cg, "memory.events")}


def enforcement_report(before: dict, after: dict, *, children_peak_rss: int | None = None,
                       wall_seconds: float | None = None) -> dict:
    """What was measured about limit enforcement. `enforced` is True only when all of it holds.

    `before`/`after` are cgroup snapshots taken around the command; `children_peak_rss` is the largest
    RSS of any waited-for descendant, used to catch a workload that ran outside the measured cgroup.
    """
    notes: list[str] = []
    if not after.get("available") or not before.get("available"):
        return {"enforced": False, "notes": ["cgroup v2 not available (not Linux, or v1): "
                                             "limits were not measured"], "cgroup": after}
    if before.get("path") != after.get("path"):
        notes.append(f"cgroup changed during the run ({before.get('path')} -> {after.get('path')})")
    mem = after.get("memory_max")
    mem_ok = bool(mem) and mem.isdigit() and int(mem) <= TARGET_MEMORY_BYTES  # a tighter cap is also proof
    swap = after.get("memory_swap_max")
    cpus = _cpu_limit(after.get("cpu_max"))
    pinned = _cpuset_count(after.get("cpuset_cpus"))
    cpu_ok = (cpus is not None and cpus <= TARGET_CPUS) or (pinned is not None and pinned <= TARGET_CPUS)
    for ok, msg in ((mem_ok, f"memory.max is {mem!r}, need a byte count <= {TARGET_MEMORY_BYTES}"),
                    (swap == "0", f"memory.swap.max is {swap!r}, need '0'"),
                    (cpu_ok, f"cpu.max is {after.get('cpu_max')!r} and cpuset.cpus.effective is "
                             f"{after.get('cpuset_cpus')!r}: need a quota or a pin of <= {TARGET_CPUS} CPUs")):
        if not ok:
            notes.append(msg)
    peak = after.get("memory_peak")
    if peak is None:
        notes.append("memory.peak unavailable (needs Linux 5.19+): peak charged memory not measured")
    elif peak > TARGET_MEMORY_BYTES:
        notes.append(f"memory.peak {peak} exceeds {TARGET_MEMORY_BYTES}")
    if children_peak_rss is not None:
        if children_peak_rss > TARGET_MEMORY_BYTES:
            notes.append(f"a single process reached RSS {children_peak_rss}, over {TARGET_MEMORY_BYTES}")
        if peak is not None and children_peak_rss > peak:
            notes.append(f"largest child RSS {children_peak_rss} exceeds memory.peak {peak}: part of the "
                         "workload is charged elsewhere (ran outside this cgroup, or its file cache was "
                         "charged to another cgroup); peak understates real use")
    if after.get("memory_swap_current"):
        notes.append(f"{after['memory_swap_current']} bytes were swapped out")
    ev_b, ev_a = before.get("events", {}), after.get("events", {})
    kills = ev_a.get("oom_kill", 0) - ev_b.get("oom_kill", 0) + \
        ev_a.get("oom_group_kill", 0) - ev_b.get("oom_group_kill", 0)
    if kills:
        notes.append(f"{kills} OOM kill(s) occurred during the run")
    cpu_seconds = avg_cpus = None
    u0, u1 = before.get("cpu_usage_usec"), after.get("cpu_usage_usec")
    if u0 is None or u1 is None:
        notes.append("cpu.stat usage_usec unavailable: CPU use not measured")
    elif wall_seconds:
        cpu_seconds = (u1 - u0) / 1e6
        avg_cpus = cpu_seconds / wall_seconds
        if avg_cpus > TARGET_CPUS * 1.05:
            notes.append(f"used {avg_cpus:.2f} CPUs on average over the run (> {TARGET_CPUS}): the CPU "
                         "limit was not binding for the workload")
    throttled = None
    if before.get("cpu_throttled") is not None and after.get("cpu_throttled") is not None:
        throttled = after["cpu_throttled"] - before["cpu_throttled"]
    return {"enforced": not notes, "notes": notes, "cgroup": after, "oom_kills_during_run": kills,
            "peak_within_limit": peak is not None and peak <= TARGET_MEMORY_BYTES,
            "cpu_seconds": cpu_seconds, "average_cpus": avg_cpus, "throttled_periods": throttled}


# ---------------------------------------------------------------- running the command

def _children_peak_rss_bytes() -> int | None:
    """Largest single descendant RSS so far (Linux/macOS only). Not a sum across workers."""
    try:
        import resource
    except ImportError:
        return None
    peak = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    return int(peak) * (1 if sys.platform == "darwin" else 1024)


def split_command(text: str) -> list[str]:
    """shlex split; on Windows keep backslashes literal and drop the quotes around each token."""
    if os.name != "nt":
        return shlex.split(text)
    return [t[1:-1] if len(t) > 1 and t[0] == t[-1] and t[0] in "\"'" else t
            for t in shlex.split(text, posix=False)]


def build_command(template: list[str], input_path: Path, output_path: Path) -> list[str]:
    return [t.replace("{input}", str(input_path)).replace("{output}", str(output_path))
             .replace("{python}", sys.executable) for t in template]


def _program(token: str) -> str:
    name = re.split(r"[\\/]", token)[-1].lower()
    return re.sub(r"\.(exe|cmd|bat)$", "", name)


def classify_command(template: list[str]) -> str:
    """Which program a command template runs, from its argv structure (no shell is involved).

    opennav-cli            opennav batch {input} {output} ...   |  python -m opennav[.cli] batch {input} {output} ...
    opennav-native-metro   python -m opennav.engine.native {input} {output} ...   (Atlanta only)
    synthetic              anything that names the synthetic stand-in
    unrecognized           everything else: never certifiable, because nothing proves it is OpenNav
    """
    if any("synthetic_batch" in t for t in template):
        return "synthetic"
    if not template:
        return "unrecognized"
    prog, rest = _program(template[0]), template[1:]
    if prog == "opennav":
        verb = rest[:1]
    elif prog.startswith("python") or template[0] == "{python}":
        i = 0
        while i < len(rest) and rest[i].startswith("-") and rest[i] != "-m":
            i += 1  # interpreter flags such as -I or -u
        if i + 1 >= len(rest) or rest[i] != "-m":
            return "unrecognized"
        module, rest = rest[i + 1], rest[i + 2:]
        if module == "opennav.engine.native":
            return "opennav-native-metro" if rest[:2] == ["{input}", "{output}"] else "unrecognized"
        if module not in ("opennav", "opennav.cli"):
            return "unrecognized"
        verb = rest[:1]
    else:
        return "unrecognized"
    if verb == ["batch"] and rest[1:3] == ["{input}", "{output}"]:
        return "opennav-cli"
    return "unrecognized"


_REPORTED = (re.compile(r"batch: (\d+) rows, (\d+) routed, (\d+) failed"),
             re.compile(r"routed=(\d+) failed=(\d+)"))


def reported_counts(stderr: str) -> dict | None:
    """The routed/failed counts the command itself printed (opennav batch / native), or None."""
    for line in reversed(stderr.splitlines()):
        m = _REPORTED[0].search(line)
        if m:
            return {"rows": int(m[1]), "routed": int(m[2]), "failed": int(m[3])}
        m = _REPORTED[1].search(line)
        if m:
            return {"routed": int(m[1]), "failed": int(m[2])}
    return None


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _tail(path: Path, n: int = 2000) -> str:
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        fh.seek(max(0, fh.tell() - n))
        return fh.read().decode("utf-8", "replace")


def _children_cpu_seconds() -> float | None:
    try:
        import resource
    except ImportError:
        return None
    r = resource.getrusage(resource.RUSAGE_CHILDREN)
    return r.ru_utime + r.ru_stime


def _kill_tree(proc: subprocess.Popen) -> None:
    """Kill the command and its workers so none outlives the run (a leftover would skew the next one)."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
        else:
            import signal
            os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass
    proc.kill()
    proc.wait()


def run_once(cmd: list[str], input_path: Path, output_path: Path, *, kind: str = "unrecognized",
             timeout: float | None = DEFAULT_TIMEOUT_SECONDS) -> dict:
    if output_path.exists():
        output_path.unlink()
    log_out, log_err = output_path.with_name("stdout.log"), output_path.with_name("stderr.log")
    cg_before = cgroup_snapshot()
    cpu_before = _children_cpu_seconds()
    timed_out = False
    t0 = time.perf_counter()
    # Output goes to files, not pipes: a chatty command must not grow this process (which is itself
    # inside the memory-limited cgroup) and the tail is all that is reported.
    with open(log_out, "wb") as fo, open(log_err, "wb") as fe:
        popen_kw = {"start_new_session": True} if os.name != "nt" else {}
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=fo, stderr=fe, **popen_kw)
        try:
            proc_code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc_code, timed_out = None, True
            _kill_tree(proc)
    wall = time.perf_counter() - t0
    cg_after = cgroup_snapshot()
    cpu_after = _children_cpu_seconds()
    rss = _children_peak_rss_bytes()
    stderr_tail = _tail(log_err)
    out: dict = {"command": cmd, "command_kind": kind, "exit_code": proc_code, "timed_out": timed_out,
                 "wall_seconds": round(wall, 3), "stderr_tail": stderr_tail, "stdout_tail": _tail(log_out, 500),
                 "children_peak_rss_bytes": rss, "reported_counts": reported_counts(stderr_tail),
                 "children_cpu_seconds": None if cpu_before is None or cpu_after is None
                 else round(cpu_after - cpu_before, 3)}
    if proc_code == 0 and output_path.exists():
        v = validate_output(input_path, output_path)
        out["validation"] = asdict(v)
        out["output_bytes"] = output_path.stat().st_size
        out["output_sha256"] = file_sha256(output_path)
        rows = v.input_rows
        out["rows_per_hour"] = round(rows / wall * 3600) if wall > 0 else None
        out["successes_per_hour"] = round(v.successes / wall * 3600) if wall > 0 else None
    else:
        out["validation"] = None
    out["enforcement"] = enforcement_report(cg_before, cg_after, children_peak_rss=rss, wall_seconds=wall)
    return out


def verdict(run: dict, *, synthetic: bool = False) -> dict:
    """Certified only if everything was measured and met; otherwise list why not.

    `numbers_met` is the 100,000-successes / 3,600 s / 2 CPU / 1 GB / no-swap acceptance on a real
    OpenNav command; `certified` also needs national evidence scope. A metro run can have
    numbers_met without being certified: it says nothing about the Lower 48.
    """
    reasons: list[str] = []
    kind = run.get("command_kind", "unrecognized")
    if synthetic or kind == "synthetic":
        reasons.append("synthetic router cannot certify OpenNav")
    elif kind not in KINDS_REAL:
        reasons.append("command is not a recognised OpenNav entry point (opennav batch, "
                       "python -m opennav batch, python -m opennav.engine.native): nothing proves it is OpenNav")
    v = run.get("validation")
    if run.get("timed_out"):
        reasons.append("command timed out and was killed")
    elif run["exit_code"] != 0:
        reasons.append(f"command exited {run['exit_code']}")
    if v is None:
        reasons.append("no output to validate")
    else:
        if not (v["problem_count"] == 0 and v["input_rows"] == v["output_rows"]):
            reasons.append("output failed row-identity/finite-result validation")
        if v["successes"] < TARGET_ROWS:
            reasons.append(f"only {v['successes']} successful routes; acceptance needs {TARGET_ROWS} "
                           "(failed rows and input rows do not count)")
        elif v.get("distinct_successes", 0) < TARGET_ROWS:
            reasons.append(f"only {v.get('distinct_successes', 0)} distinct successful trips; "
                           f"duplicated rows do not count toward {TARGET_ROWS}")
        if v["unexpected_errors"]:
            reasons.append(f"{v['unexpected_errors']} valid trips returned errors (not counted as routes)")
        if v.get("implausible"):
            reasons.append(f"{v['implausible']} results are not plausible road routes")
        rc = run.get("reported_counts")
        if rc and rc["routed"] != v["successes"]:
            reasons.append(f"command reported {rc['routed']} routed but the output holds {v['successes']} "
                           "valid successes")
    if run["wall_seconds"] > TARGET_SECONDS:
        reasons.append(f"wall time {run['wall_seconds']}s exceeds {TARGET_SECONDS:.0f}s")
    enf = run["enforcement"]
    if not enf["enforced"]:
        why = "; ".join(enf.get("notes", []))
        reasons.append("memory/CPU/swap enforcement not measured or not met" + (f": {why}" if why else ""))
    scope = v.get("scope", "unknown") if v else "none"
    numbers_met = not reasons
    if scope != "national":
        reasons.append(f"evidence scope is {scope!r}: the successful routes do not span the Lower 48 "
                       "(a metro or regional run is not national certification)")
    return {"certified": not reasons, "numbers_met": numbers_met, "scope": scope, "reasons": reasons}


# ---------------------------------------------------------------- CLI

def synthetic_command() -> list[str]:
    return [sys.executable, str(Path(__file__).with_name("synthetic_batch.py")), "{input}", "{output}"]


THREAD_ENV = ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENNAV_DATA_DIR")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--command", help='batch command with {input} and {output} ({python} = this interpreter), '
                                      'e.g. "opennav batch {input} {output}"')
    ap.add_argument("--synthetic", action="store_true", help="use the portable synthetic router (smoke test only)")
    ap.add_argument("--input", type=Path, help="existing input CSV; generated when omitted")
    ap.add_argument("--rows", type=int, default=TARGET_ROWS, help="rows to generate (default 100000)")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--invalid-fraction", type=float, default=0.0,
                    help="fraction of generated rows with invalid coordinates (must come back as errors)")
    ap.add_argument("--repeat", type=int, default=1, help="runs; later runs are warm unless caches are dropped")
    ap.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS,
                    help=f"kill the command after this many seconds (default {DEFAULT_TIMEOUT_SECONDS:.0f}); 0 = never")
    ap.add_argument("--require-certified", action="store_true",
                    help="exit 3 unless every run is certified (default: exit 0 means only that the output was valid)")
    ap.add_argument("--data-dir", type=Path, help="prebuilt data to report disk use for")
    ap.add_argument("--workdir", type=Path, help="where generated files go (default: a temp dir)")
    ap.add_argument("--report", type=Path, help="write the JSON report here as well")
    args = ap.parse_args(argv)

    if bool(args.command) == bool(args.synthetic):
        ap.error("give exactly one of --command or --synthetic")
    if args.timeout < 0:
        ap.error("--timeout must be >= 0")
    template = synthetic_command() if args.synthetic else split_command(args.command)
    if not any("{input}" in t for t in template) or not any("{output}" in t for t in template):
        ap.error("command must contain {input} and {output}")
    kind = "synthetic" if args.synthetic else classify_command(template)

    with tempfile.TemporaryDirectory(dir=args.workdir, ignore_cleanup_errors=True) as tmp:
        tmpdir = Path(tmp)
        input_path = args.input
        generated = input_path is None
        if generated:
            input_path = tmpdir / "input.csv"
            generate_input(input_path, args.rows, args.seed, args.invalid_fraction)
        output_path = tmpdir / "output.csv"
        runs = []
        for i in range(max(1, args.repeat)):
            r = run_once(build_command(template, input_path, output_path), input_path, output_path,
                         kind=kind, timeout=args.timeout or None)
            r["run"] = i + 1
            r["verdict"] = verdict(r, synthetic=args.synthetic)
            runs.append(r)
        report = {"harness": "opennav batch benchmark", "synthetic": kind == "synthetic", "command_kind": kind,
                  "targets": {"rows": TARGET_ROWS, "seconds": TARGET_SECONDS,
                              "memory_bytes": TARGET_MEMORY_BYTES, "cpus": TARGET_CPUS},
                  "hardware": hardware_report(), "input_bytes": input_path.stat().st_size,
                  "input_sha256": file_sha256(input_path), "input_generated": generated,
                  "env": {k: os.environ.get(k) for k in THREAD_ENV},
                  "data_dir_bytes": dir_size_bytes(args.data_dir) if args.data_dir else None,
                  "certified": all(r["verdict"]["certified"] for r in runs),
                  "numbers_met": all(r["verdict"]["numbers_met"] for r in runs),
                  "scope": runs[0]["verdict"]["scope"] if len({r["verdict"]["scope"] for r in runs}) == 1 else "mixed",
                  "runs": runs}
        if kind == "synthetic":
            report["note"] = "synthetic router: validates the harness only, says nothing about OpenNav"
    text = json.dumps(report, indent=2)
    if args.report:
        args.report.write_text(text, encoding="utf-8")
    print(text)
    # Exit status: 0 means the output was valid, not that the target was certified (see --require-certified).
    ok = all(r["exit_code"] == 0 and r["validation"] and r["validation"]["problem_count"] == 0
             and r["validation"]["input_rows"] == r["validation"]["output_rows"] for r in runs)
    if not ok:
        return 1
    return 3 if args.require_certified and not report["certified"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
