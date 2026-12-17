"""In-process memory ledger: the design's budget lines (docs/national-tiles.md 8.2, 8.4) as byte counts.

Components register what they hold under a *line* and a *key*; the ledger keeps per-line current and peak
values and the peak of the total, with the per-line split at that peak. Nothing is inferred from object
sizes: each entry states its basis.

* ``os``     the process's own charged memory read from the OS once (the ``runtime`` line: interpreter,
             imported modules and allocator state, measured after imports and before any data is loaded);
* ``nbytes`` exact byte counts of buffers and numpy arrays the component owns;
* ``model``  a documented per-item estimate for state the component cannot see (e.g. search labels).

The ledger is the control loop (the tile cache evicts on its own byte count) and a cross-check of the meter;
it is never the qualifying number. Python objects, allocator fragmentation and native scratch not reported
by a component are *not* in it: that is what the ledger-vs-meter comparison exposes.

Usage is opt-in and free when off: components take ``ledger=None`` and fall back to ``active_ledger()``,
which is ``None`` unless ``activate()`` was called in this process.
"""
from __future__ import annotations

import os
import sys
import time
from typing import Callable

LINES = {
    "runtime": "interpreter + imported modules, read from the OS after imports (one reading, not accounted)",
    "graph": "monolithic RoadGraph arrays",
    "cost_model": "monolithic CostModel arrays",
    "router": "monolithic Router arrays (turn arcs, snap index)",
    "skeleton": "shared read-only package metadata (manifest, extents, boundaries)",
    "tile_cache": "TileCache: raw tile bytes + derived weight arrays",
    "path_check": "runtime allowed-edge check (tiles.allowed.PathGuard): tiles read to check returned routes",
    "pages": "native weighted pages + prepared immutable page/transit LRU",
    "overlay": "lower-bound graph / shortcut overlay",
    "snap_index": "snap order ranks and spatial snap blocks",
    "scratch": "per-query search state",
    "io_buffers": "trip input / result chunks held by this process",
}

_ACTIVE: "Ledger | None" = None


def activate(ledger: "Ledger | None" = None) -> "Ledger":
    """Make `ledger` (or a new one) the process-wide ledger components pick up by default."""
    global _ACTIVE
    _ACTIVE = ledger if ledger is not None else Ledger()
    return _ACTIVE


def deactivate() -> None:
    global _ACTIVE
    _ACTIVE = None


def active_ledger() -> "Ledger | None":
    return _ACTIVE


class Ledger:
    def __init__(self, owner: str = "main"):
        self.owner = owner
        self.pid = os.getpid()
        self._entries: dict[tuple[str, object], int] = {}
        self._basis: dict[str, str] = {}
        self._line: dict[str, int] = {}
        self._line_peak: dict[str, int] = {}
        self._gauges: dict[tuple[str, object], Callable[[], int]] = {}
        self.total = 0
        self.peak = 0
        self.peak_lines: dict[str, int] = {}
        self.peak_at = None
        self._t0 = time.monotonic()
        self.updates = 0

    # ---------------------------------------------------------------- recording
    def set(self, line: str, key, nbytes: int, basis: str = "nbytes") -> None:
        """Set the bytes held by (line, key). 0 releases it."""
        nbytes = int(nbytes)
        old = self._entries.get((line, key), 0)
        if nbytes == old:
            return
        if nbytes:
            self._entries[(line, key)] = nbytes
        else:
            self._entries.pop((line, key), None)
        self._basis.setdefault(line, basis)
        cur = self._line.get(line, 0) + nbytes - old
        self._line[line] = cur
        if cur > self._line_peak.get(line, 0):
            self._line_peak[line] = cur
        self.total += nbytes - old
        self.updates += 1
        if self.total > self.peak:
            self.peak = self.total
            self.peak_lines = {k: v for k, v in self._line.items() if v}
            self.peak_at = round(time.monotonic() - self._t0, 3)

    def add(self, line: str, key, delta: int, basis: str = "nbytes") -> None:
        self.set(line, key, self._entries.get((line, key), 0) + int(delta), basis)

    def release(self, line: str, key) -> None:
        self.set(line, key, 0)
        self._gauges.pop((line, key), None)

    def gauge(self, line: str, key, fn: Callable[[], int], basis: str = "nbytes") -> None:
        """Register a callable polled by `sample()` (for components that keep their own byte count)."""
        self._gauges[(line, key)] = fn
        self._basis.setdefault(line, basis)
        self.set(line, key, fn(), basis)

    def sample(self) -> None:
        for (line, key), fn in list(self._gauges.items()):
            self.set(line, key, fn())

    def mark_runtime(self) -> int:
        """Record this process's charged memory now as the `runtime` line (call after imports, before data)."""
        mem = process_memory()
        n = mem.get("charged") or 0
        self.set("runtime", "process", n, basis="os")
        return n

    # ---------------------------------------------------------------- reading
    def line(self, line: str) -> int:
        return self._line.get(line, 0)

    def report(self) -> dict:
        self.sample()
        lines = {}
        for name in sorted(set(self._line) | set(self._line_peak)):
            lines[name] = {"current": self._line.get(name, 0), "peak": self._line_peak.get(name, 0),
                           "basis": self._basis.get(name, "nbytes")}
        return {"owner": self.owner, "pid": self.pid, "total": self.total, "peak": self.peak,
                "peak_at_s": self.peak_at, "peak_lines": dict(self.peak_lines), "lines": lines,
                "updates": self.updates, "line_help": {k: LINES[k] for k in lines if k in LINES}}


def merge_reports(reports: list[dict]) -> dict:
    """Combine per-process ledgers. The peak is the sum of per-process peaks: an upper bound on the peak of
    the sum (processes need not peak together), stated as such in every report."""
    lines: dict[str, int] = {}
    for r in reports:
        for name, v in (r.get("peak_lines") or {}).items():
            lines[name] = lines.get(name, 0) + v
    return {"processes": len(reports), "peak_sum_of_process_peaks": sum(r.get("peak", 0) for r in reports),
            "peak_lines": lines, "per_process": reports}


# -------------------------------------------------------------------- OS process memory
def process_memory(pid: int | None = None) -> dict:
    """This process's memory as the OS reports it. `charged` is the per-process figure that sums to the meter's
    comparable figure: Windows: private commit (`PrivateUsage`, what a Job Object limits and sums); Linux:
    anonymous resident memory (`RssAnon`, which sums to cgroup `memory.stat anon`). File-backed pages (shared
    libraries, mapped files) are excluded on purpose: RSS counts them once per process, while a cgroup charges
    each page at most once, and only if this group faulted it in first. Missing values are omitted."""
    if sys.platform == "win32":
        return _win_process_memory(pid)
    out: dict = {}
    try:
        with open(f"/proc/{pid or 'self'}/status", encoding="ascii") as f:
            for line in f:
                k, _, v = line.partition(":")
                if k in ("VmRSS", "VmHWM", "RssAnon", "RssFile", "RssShmem", "VmSwap"):
                    out[k] = int(v.split()[0]) * 1024
    except OSError:
        return out
    if "RssAnon" in out:
        out["charged"] = out["RssAnon"]
    return out


def _win_process_memory(pid: int | None) -> dict:
    import ctypes as ct
    from ctypes import wintypes as wt

    class PMC(ct.Structure):
        _fields_ = [("cb", wt.DWORD), ("PageFaultCount", wt.DWORD), ("PeakWorkingSetSize", ct.c_size_t),
                    ("WorkingSetSize", ct.c_size_t), ("QuotaPeakPagedPoolUsage", ct.c_size_t),
                    ("QuotaPagedPoolUsage", ct.c_size_t), ("QuotaPeakNonPagedPoolUsage", ct.c_size_t),
                    ("QuotaNonPagedPoolUsage", ct.c_size_t), ("PagefileUsage", ct.c_size_t),
                    ("PeakPagefileUsage", ct.c_size_t), ("PrivateUsage", ct.c_size_t)]

    k32 = ct.WinDLL("kernel32", use_last_error=True)
    psapi = ct.WinDLL("psapi", use_last_error=True)
    psapi.GetProcessMemoryInfo.argtypes = [wt.HANDLE, ct.POINTER(PMC), wt.DWORD]
    psapi.GetProcessMemoryInfo.restype = wt.BOOL
    k32.OpenProcess.restype = wt.HANDLE
    k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    k32.GetCurrentProcess.restype = wt.HANDLE
    if pid is None or pid == os.getpid():
        h, close = k32.GetCurrentProcess(), False
    else:
        h, close = k32.OpenProcess(0x1000 | 0x0010, False, pid), True  # QUERY_LIMITED_INFORMATION | VM_READ
        if not h:
            return {}
    try:
        c = PMC()
        c.cb = ct.sizeof(PMC)
        if not psapi.GetProcessMemoryInfo(h, ct.byref(c), c.cb):
            return {}
        return {"WorkingSetSize": c.WorkingSetSize, "PeakWorkingSetSize": c.PeakWorkingSetSize,
                "PrivateUsage": c.PrivateUsage, "PeakPagefileUsage": c.PeakPagefileUsage,
                "charged": c.PrivateUsage}
    finally:
        if close:
            k32.CloseHandle(h)


def arrays_nbytes(obj, depth: int = 1, _seen=None) -> int:
    """Sum of `.nbytes` of numpy arrays reachable from `obj`'s attributes (and dict/list values) up to
    `depth` levels. Shared arrays are counted once. Used for the monolithic engine, whose arrays are not
    otherwise registered; Python objects (lists of strings, dicts) are not counted."""
    seen = _seen if _seen is not None else set()
    total = 0

    def visit(v, d):
        nonlocal total
        if id(v) in seen:
            return
        nb = getattr(v, "nbytes", None)
        if isinstance(nb, int) and hasattr(v, "dtype"):
            root = v
            while getattr(root, "base", None) is not None and hasattr(root.base, "dtype"):
                root = root.base
            if id(root) in seen:
                return
            seen.add(id(root))
            seen.add(id(v))
            total += root.nbytes if root is not v else nb
            return
        if d <= 0:
            return
        seen.add(id(v))
        if isinstance(v, dict):
            for x in v.values():
                visit(x, d - 1)
        elif isinstance(v, (list, tuple)):
            for x in v:
                visit(x, d - 1)
        elif hasattr(v, "__dict__") and not isinstance(v, type):
            for x in vars(v).values():
                visit(x, d - 1)

    visit(obj, depth)
    return total
