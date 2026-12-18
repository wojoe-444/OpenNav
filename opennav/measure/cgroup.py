"""Linux cgroup v2: read the group a process runs in, and run a workload in a limited group (`CgroupMeter`).

The snapshot helpers are shared with `benchmarks/batch_benchmark.py` (#54), which imports them from here.
Every value that cannot be read is None and is reported as unmeasured, never guessed.
"""
from __future__ import annotations

import os
import subprocess
import threading
import time
from pathlib import Path

CGROUP_ROOT = Path("/sys/fs/cgroup")


def _read(path) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return None


def _cgroup_dir() -> Path | None:
    """The cgroup v2 directory this process runs in, or None."""
    line = _read("/proc/self/cgroup")
    if not line or not (CGROUP_ROOT / "cgroup.controllers").exists():
        return None
    for entry in line.splitlines():
        if entry.startswith("0::"):
            return CGROUP_ROOT / entry[3:].lstrip("/")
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


def _cpuset_first(text: str | None, n: int) -> str | None:
    """The first `n` CPUs of a cpuset list, as a cpuset list ('0-1')."""
    if not text:
        return None
    cpus: list[int] = []
    try:
        for part in text.split(","):
            lo, _, hi = part.partition("-")
            cpus.extend(range(int(lo), int(hi or lo) + 1))
    except ValueError:
        return None
    return ",".join(str(c) for c in cpus[:n]) if len(cpus) >= n else None


def _kv(cg: Path, name: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for line in (_read(cg / name) or "").splitlines():
        k, _, val = line.partition(" ")
        if val.strip().isdigit():
            out[k] = int(val)
    return out


def io_stat(cg: Path) -> dict | None:
    """`io.stat` of a group summed over devices: rbytes, wbytes, rios, wios, dbytes, dios (bytes and requests
    that reached the block layer, so page-cache hits are not in it). None when the file is missing (the io
    controller is not enabled for the group) or unreadable; an empty file (no I/O yet) is all zeros."""
    text = _read(cg / "io.stat")
    if text is None:
        return None
    out = {k: 0 for k in ("rbytes", "wbytes", "rios", "wios", "dbytes", "dios")}
    devices = set()
    for line in text.splitlines():
        dev, *fields = line.split()
        devices.add(dev)
        for f in fields:
            k, _, v = f.partition("=")
            if k in out and v.isdigit():
                out[k] += int(v)
    out["devices"] = len(devices)
    return out


#: memory.stat counters reported at the end of a run (cumulative over the group's life: the group is fresh)
STAT_COUNTERS = ("anon", "file", "file_mapped", "active_file", "inactive_file", "pgfault", "pgmajfault",
                 "workingset_refault_anon", "workingset_refault_file", "pgscan", "pgsteal")


def smaps_rollup(pids) -> dict:
    """Sum of /proc/<pid>/smaps_rollup over `pids` (design 8.2's diagnostic SmapsMeter: Pss counts a shared
    page once across the processes; page cache that nobody maps is not in it). Values in bytes; processes that
    exited or cannot be read are counted in `unreadable`."""
    want = ("Rss", "Pss", "Pss_Anon", "Pss_File", "Pss_Shmem", "Private_Dirty", "Swap")
    out = {k: 0 for k in want}
    out["processes"] = out["unreadable"] = 0
    for pid in pids:
        text = _read(f"/proc/{pid}/smaps_rollup")
        if text is None:
            out["unreadable"] += 1
            continue
        out["processes"] += 1
        for line in text.splitlines():
            k, _, rest = line.partition(":")
            parts = rest.split()
            if k in want and parts and parts[0].isdigit():
                out[k] += int(parts[0]) * 1024  # kB
    return out


def cgroup_snapshot(cg: Path | None = None) -> dict:
    """Limits and counters of a cgroup (default: the one we run in); missing values are None."""
    cg = cg or _cgroup_dir()
    if cg is None:
        return {"available": False}

    def num(name: str) -> int | None:
        t = _read(cg / name)
        return int(t) if t and t.isdigit() else None

    cpu_stat = _kv(cg, "cpu.stat")
    return {"available": True, "path": str(cg), "memory_max": _read(cg / "memory.max"),
            "memory_swap_max": _read(cg / "memory.swap.max"), "cpu_max": _read(cg / "cpu.max"),
            "cpuset_cpus": _read(cg / "cpuset.cpus.effective"),
            "memory_peak": num("memory.peak"), "memory_current": num("memory.current"),
            "memory_swap_current": num("memory.swap.current"),
            "cpu_usage_usec": cpu_stat.get("usage_usec"), "cpu_throttled": cpu_stat.get("nr_throttled"),
            "events": _kv(cg, "memory.events"), "io": io_stat(cg)}


def limits_check(snap: dict, memory_max: int, cpus: int) -> list[str]:
    """Problems with the limits read back from a cgroup snapshot (empty = the requested limits hold)."""
    notes = []
    mem = snap.get("memory_max")
    if not (mem and mem.isdigit() and int(mem) <= memory_max):
        notes.append(f"memory.max is {mem!r}, need a byte count <= {memory_max}")
    if snap.get("memory_swap_max") != "0":
        notes.append(f"memory.swap.max is {snap.get('memory_swap_max')!r}, need '0'")
    quota, pinned = _cpu_limit(snap.get("cpu_max")), _cpuset_count(snap.get("cpuset_cpus"))
    if not ((quota is not None and quota <= cpus) or (pinned is not None and pinned <= cpus)):
        notes.append(f"cpu.max {snap.get('cpu_max')!r} / cpuset.cpus.effective {snap.get('cpuset_cpus')!r}: "
                     f"need a quota or pin of <= {cpus} CPUs")
    if snap.get("memory_peak") is None:
        notes.append("memory.peak unreadable (needs Linux >= 5.19)")
    return notes


def io_delta(before: dict | None, after: dict | None, wall_s: float | None) -> dict:
    """Physical I/O of a run from two `io_stat` readings (G8: bytes the group read from the device, not
    logical bytes the program asked for). `read_mb_per_s` is over the whole run's wall time; reads are
    attributed to the group that caused them, including page-cache readahead."""
    if before is None or after is None:
        return {"measured": False, "reason": "io.stat unreadable (io controller not enabled for the group?)"}
    d = {k: after.get(k, 0) - before.get(k, 0) for k in ("rbytes", "wbytes", "rios", "wios")}
    return {"measured": True, "source": "cgroup v2 io.stat (block layer, all devices)", **d,
            "devices": after.get("devices"),
            "read_mb_per_s": round(d["rbytes"] / 1e6 / wall_s, 3) if wall_s else None}


def routing_io(route_start: dict | None, steady: dict | None) -> dict:
    """Physical reads of the routing phase alone: io.stat read when the workload started routing (every engine
    loaded) and again at the steady reading (after the last route, every process still alive). Load-time reads
    (libraries, graph, bounds, snap index) are outside it."""
    a, b = (route_start or {}).get("io"), (steady or {}).get("io")
    if a is None or b is None:
        return {"measured": False, "reason": "no io.stat reading at route start and after the last route "
                                             "(handshake not answered, or io controller not enabled)"}
    return {"measured": True, "source": "cgroup v2 io.stat at route start and after the last route",
            "rbytes": b["rbytes"] - a["rbytes"], "rios": b["rios"] - a["rios"],
            "seconds": round(steady["t"] - route_start["t"], 3)}


def cgroup_available() -> bool:
    return (CGROUP_ROOT / "cgroup.controllers").exists()


class CgroupMeter:
    """Run a command in a cgroup v2 group with memory.max, memory.swap.max=0 and a CPU limit; sample it.

    mode "create": make a fresh child group under `parent` (needs write access to it and to the source and
    destination `cgroup.procs`: in practice root, or a delegated subtree). The workload joins it before exec
    (`preexec_fn`), so every byte it and its children charge is in the group, including file cache it reads
    for the first time. When run as root via sudo the workload drops back to SUDO_UID/SUDO_GID.
    mode "self": measure the group this process already runs in (e.g. `systemd-run --scope -p MemoryMax=...`);
    the launcher's own few MB are then included.
    """

    kind = "linux-cgroup-v2"
    qualifying = True
    io_marks = True  # answers the workload's route-start handshake (io.stat at the start of routing)

    def __init__(self, memory_max: int, cpus: int = 2, *, mode: str = "create", parent: Path | None = None,
                 sample_hz: float = 10.0, drop_privileges: bool = True):
        if mode not in ("create", "self"):
            raise ValueError("mode must be 'create' or 'self'")
        self.memory_max, self.cpus, self.mode = int(memory_max), int(cpus), mode
        self.parent = Path(parent) if parent else CGROUP_ROOT
        self.interval = 1.0 / sample_hz
        self.drop_privileges = drop_privileges
        self.path: Path | None = None
        self.setup_notes: list[str] = []
        self.samples = 0
        self.max_sample: dict = {}
        self.max_anon = 0
        self.sync_dir: Path | None = None
        self.steady: dict | None = None
        self.route_start: dict | None = None
        self._stop = threading.Event()

    # ------------------------------------------------------------ setup
    def _write(self, name: str, value: str, required: bool = True) -> bool:
        try:
            (self.path / name).write_text(value)
            return True
        except OSError as e:
            if required:
                raise RuntimeError(f"cannot write {value!r} to {self.path / name}: {e}") from None
            self.setup_notes.append(f"could not write {name}={value!r}: {e.strerror}")
            return False

    def setup(self) -> Path:
        if not cgroup_available():
            raise RuntimeError("cgroup v2 is not mounted at /sys/fs/cgroup (not Linux, or cgroup v1)")
        if self.mode == "self":
            self.path = _cgroup_dir()
            if self.path is None:
                raise RuntimeError("cannot find this process's cgroup v2 directory")
            return self.path
        want = {"memory", "cpu", "cpuset", "io"}       # io: physical reads (io.stat) for G8; optional
        have = set((_read(self.parent / "cgroup.subtree_control") or "").split())
        avail = set((_read(self.parent / "cgroup.controllers") or "").split())
        for c in sorted((want & avail) - have):
            try:
                (self.parent / "cgroup.subtree_control").write_text(f"+{c}")
            except OSError as e:
                self.setup_notes.append(f"could not enable +{c} in {self.parent}: {e.strerror}")
        self.path = self.parent / f"opennav-measure-{os.getpid()}-{int(time.time())}"
        self.path.mkdir()
        self._write("memory.max", str(self.memory_max))
        self._write("memory.swap.max", "0")
        self._write("cpu.max", f"{self.cpus * 100000} 100000", required=False)
        if (self.path / "cpuset.cpus").exists():
            first = _cpuset_first(_read(self.parent / "cpuset.cpus.effective"), self.cpus)
            if first:
                self._write("cpuset.cpus", first, required=False)
        return self.path

    def _drop_ids(self):
        uid, gid = os.environ.get("SUDO_UID"), os.environ.get("SUDO_GID")
        if self.mode == "create" and self.drop_privileges and os.geteuid() == 0 and uid and gid:
            return int(uid), int(gid)
        return None

    def prepare_dir(self, path: Path) -> None:
        """Make a launcher-created directory usable by the workload after it drops privileges."""
        ids = self._drop_ids()
        if ids:
            os.chown(path, *ids)

    def _preexec(self):
        procs = str(self.path / "cgroup.procs")
        ids = self._drop_ids()

        def join():
            with open(procs, "w") as f:
                f.write("0")
            if ids:
                os.setgroups([])
                os.setgid(ids[1])
                os.setuid(ids[0])
        return join

    # ------------------------------------------------------------ run
    def _sample_loop(self):
        while not self._stop.wait(self.interval):
            self._sample()

    def _check_route_start(self):
        if self.sync_dir is None or self.route_start is not None \
                or not (self.sync_dir / "route_start.json").exists():
            return
        self.route_start = {"io": io_stat(self.path), "t": round(time.monotonic() - self._t0, 3)}
        (self.sync_dir / "route_start.ack").write_text("1")

    def _check_steady(self):
        if self.sync_dir is None or self.steady is not None or not (self.sync_dir / "steady.json").exists():
            return
        cur = _read(self.path / "memory.current")
        st = _kv(self.path, "memory.stat")
        pids = [p for p in (_read(self.path / "cgroup.procs") or "").split() if p.isdigit()]
        self.steady = {"memory_current": int(cur) if cur and cur.isdigit() else None, "anon": st.get("anon"),
                       "file": st.get("file"), "file_mapped": st.get("file_mapped"),
                       "smaps": smaps_rollup(pids),
                       "comparable_bytes": st.get("anon"),
                       "comparable_source": "anon (memory.stat) after warm-up",
                       "io": io_stat(self.path), "t": round(time.monotonic() - self._t0, 3)}
        (self.sync_dir / "steady.ack").write_text("1")

    def _sample(self):
        self._check_route_start()
        self._check_steady()
        cur = _read(self.path / "memory.current")
        if not cur or not cur.isdigit():
            return
        self.samples += 1
        cur = int(cur)
        st = _kv(self.path, "memory.stat")
        self.max_anon = max(self.max_anon, st.get("anon") or 0)
        if cur >= self.max_sample.get("memory_current", -1):
            self.max_sample = {"memory_current": cur, "anon": st.get("anon"), "file": st.get("file"),
                               "file_mapped": st.get("file_mapped"), "shmem": st.get("shmem"),
                               "kernel": st.get("kernel"), "t": round(time.monotonic() - self._t0, 3)}

    def run(self, argv: list[str], *, env=None, cwd=None, stdout=None, stderr=None, timeout=None,
            sync_dir: Path | None = None) -> dict:
        if self.path is None:
            self.setup()
        self.sync_dir = Path(sync_dir) if sync_dir else None
        before = cgroup_snapshot(self.path)
        self._t0 = time.monotonic()
        kw = {"preexec_fn": self._preexec()} if self.mode == "create" else {}
        proc = subprocess.Popen(argv, env=env, cwd=cwd, stdout=stdout, stderr=stderr, **kw)
        sampler = threading.Thread(target=self._sample_loop, daemon=True)
        sampler.start()
        timed_out = False
        try:
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            if self.mode == "create":
                self._write("cgroup.kill", "1", required=False)
            proc.kill()
            rc = proc.wait()
        wall = time.monotonic() - self._t0
        self._stop.set()
        sampler.join()
        self._sample()
        after = cgroup_snapshot(self.path)
        return self._report(before, after, rc, wall, timed_out)

    def _report(self, before, after, rc, wall, timed_out) -> dict:
        ev_b, ev_a = before.get("events", {}), after.get("events", {})
        oom_kills = (ev_a.get("oom_kill", 0) - ev_b.get("oom_kill", 0)
                     + ev_a.get("oom_group_kill", 0) - ev_b.get("oom_group_kill", 0))
        u0, u1 = before.get("cpu_usage_usec"), after.get("cpu_usage_usec")
        cpu_s = (u1 - u0) / 1e6 if u0 is not None and u1 is not None else None
        problems = limits_check(after, self.memory_max, self.cpus)
        ms = self.max_sample
        comparable = ms.get("anon")
        peak = after.get("memory_peak")
        reclaim = ev_a.get("max", 0) - ev_b.get("max", 0)
        st = _kv(self.path, "memory.stat") if self.path is not None else {}
        stat_end = {k: st.get(k) for k in STAT_COUNTERS}
        binding = peak is not None and (peak >= self.memory_max - (1 << 20) or reclaim > 0)
        io = io_delta(before.get("io"), after.get("io"), wall)
        io["routing"] = routing_io(self.route_start, self.steady)
        return {
            "meter": self.kind, "qualifying": not problems, "mode": self.mode, "cgroup": str(self.path),
            "limits_requested": {"memory_max": self.memory_max, "swap_max": 0, "cpus": self.cpus},
            "limits_read_back": {k: after.get(k) for k in ("memory_max", "memory_swap_max", "cpu_max",
                                                            "cpuset_cpus")},
            "limit_problems": problems, "setup_notes": self.setup_notes,
            "returncode": rc, "timed_out": timed_out, "wall_s": round(wall, 3),
            "peak_bytes": after.get("memory_peak"), "peak_source": "memory.peak (whole group, incl. file cache)",
            "comparable_peak_bytes": comparable,
            "comparable_source": "anon (memory.stat) at the highest sampled memory.current; file_mapped is reported "
                                 "but not compared (shared pages are charged once per group, RSS counts them per "
                                 "process)",
            "at_max_sample": ms, "steady": self.steady, "samples": self.samples,
            "max_sampled_anon": self.max_anon or None, "limit_reclaim_events": reclaim, "limit_binding": binding,
            "binding_note": ("memory.peak reached the cap and the kernel reclaimed (memory.events max +"
                             f"{reclaim}): the run fits under the limit, but the peak is the cap, not the "
                             "unconstrained demand; see max_sampled_anon and an uncapped run") if binding else None, "sample_hz": round(1 / self.interval, 1),
            "oom_kills": oom_kills, "memory_events": ev_a, "memory_events_before": ev_b,
            "memory_stat_end": stat_end, "pgmajfault": stat_end.get("pgmajfault"),
            "swap_current": after.get("memory_swap_current"),
            "io": io,
            "cpu_seconds": cpu_s, "avg_cpus": (cpu_s / wall) if cpu_s is not None and wall else None,
            "cpu_throttled_periods": (after["cpu_throttled"] - before["cpu_throttled"])
            if after.get("cpu_throttled") is not None and before.get("cpu_throttled") is not None else None,
        }

    def cleanup(self) -> None:
        if self.mode == "create" and self.path is not None:
            for _ in range(50):
                try:
                    self.path.rmdir()
                    return
                except OSError:
                    time.sleep(0.1)
