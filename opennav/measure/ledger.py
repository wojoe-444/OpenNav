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
import threading
import time
from typing import Callable

LINES = {
    "runtime": "interpreter + imported modules, read from the OS after imports (one reading, not accounted)",
    "graph": "monolithic RoadGraph arrays",
    "cost_model": "monolithic CostModel arrays",
    "router": "monolithic Router arrays (turn arcs, snap index)",
    "skeleton": "shared read-only package metadata (manifest, extents, boundaries)",
    "index": "Python objects of the package index: parsed manifest beyond its file size (counted in skeleton) "
             "and the native page index (page/snap/transit entry lists)",
    "tile_cache": "TileCache: raw tile bytes + derived weight arrays",
    "path_check": "runtime allowed-edge check (tiles.allowed.PathGuard): tiles read to check returned routes, "
                  "and its per-tile sets of transition keys",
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
        # Thread routers (WP2.2) record into one ledger from several threads. The lock is held only inside
        # `set` (and the bookkeeping of `gauge`/`release`/`report`), never while a gauge function runs, so a
        # component may call `set` while holding its own lock without any lock-order cycle.
        self._lock = threading.RLock()

    # ---------------------------------------------------------------- recording
    def set(self, line: str, key, nbytes: int, basis: str = "nbytes") -> None:
        """Set the bytes held by (line, key). 0 releases it."""
        nbytes = int(nbytes)
        with self._lock:
            self._set(line, key, nbytes, basis)

    def _set(self, line: str, key, nbytes: int, basis: str) -> None:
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
        with self._lock:
            self._set(line, key, self._entries.get((line, key), 0) + int(delta), basis)

    def release(self, line: str, key) -> None:
        with self._lock:
            self._set(line, key, 0, "nbytes")
            self._gauges.pop((line, key), None)

    def gauge(self, line: str, key, fn: Callable[[], int], basis: str = "nbytes") -> None:
        """Register a callable polled by `sample()` (for components that keep their own byte count)."""
        with self._lock:
            self._gauges[(line, key)] = fn
            self._basis.setdefault(line, basis)
        self.set(line, key, fn(), basis)

    def sample(self) -> None:
        with self._lock:
            gauges = list(self._gauges.items())
        for (line, key), fn in gauges:   # outside the lock: a gauge may take its component's lock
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
        with self._lock:
            return self._report()

    def _report(self) -> dict:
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


# -------------------------------------------------------------------- allocator trim (glibc)
def _glibc_malloc_trim():
    """glibc's `malloc_trim`, or None (other C libraries, other systems)."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        import ctypes as ct
        fn = ct.CDLL(None).malloc_trim
    except (OSError, AttributeError):
        return None
    fn.argtypes = [ct.c_size_t]
    fn.restype = ct.c_int
    return fn


class AllocatorTrim:
    """`malloc_trim(0)` on glibc: return the free memory of every malloc arena (and the top of the main heap) to
    the OS. Each worker thread gets an arena, and an arena keeps the large blocks a query freed (page reads,
    numpy buffers, search state): resident memory no ledger line owns (docs/multistate-results.md section 13).

    `OPENNAV_MALLOC_TRIM` (or `setting`): "" or "0" off (default); "steady": once, before the steady-state
    reading the ledger is compared with; an integer N: also after every N trips of this process (counted over
    all its threads). The trim's own time is in the run's wall and routing CPU, and in `stats()`. A no-op where
    glibc's `malloc_trim` does not exist (Windows, macOS, musl)."""

    def __init__(self, setting: str | None = None):
        setting = (os.environ.get("OPENNAV_MALLOC_TRIM", "") if setting is None else str(setting)).strip()
        self.setting = setting
        self.every = 0
        if setting in ("", "0", "off"):
            self.enabled = False
        elif setting == "steady":
            self.enabled = True
        else:
            self.every = int(setting)
            if self.every < 0:
                raise ValueError("OPENNAV_MALLOC_TRIM must be off, steady or a trip count >= 0")
            self.enabled = self.every > 0
        self._fn = _glibc_malloc_trim() if self.enabled else None
        self._lock = threading.Lock()
        self._trips = 0
        self.calls = 0
        self.released = 0
        self.seconds = 0.0

    def note_trip(self) -> None:
        if not self.every:
            return
        with self._lock:
            self._trips += 1
            due = self._trips % self.every == 0
        if due:
            self.trim()

    def trim(self) -> None:
        if self._fn is None:
            return
        t0 = time.perf_counter()
        released = self._fn(0)
        dt = time.perf_counter() - t0
        with self._lock:
            self.calls += 1
            self.released += int(bool(released))
            self.seconds += dt

    def before_steady(self) -> None:
        if self.enabled:
            self.trim()

    def stats(self) -> dict:
        return {"scope": "this process (all its threads)", "setting": self.setting or "off",
                "available": self._fn is not None, "every_trips": self.every,
                "calls": self.calls, "released": self.released, "seconds": round(self.seconds, 4)}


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


_WIN_API = None


def _win_api():
    """kernel32/psapi bindings and the PROCESS_MEMORY_COUNTERS_EX struct, built once. Building them per call
    leaked: `ctypes.POINTER(cls)` caches a pointer type for every new Structure class, so a class defined inside
    the function stayed alive forever (8.1 KB per call measured; the Job Object meter calls this ~40 times a
    second, and its launcher grew to 2.3 GB over a 2-hour national run)."""
    global _WIN_API
    if _WIN_API is None:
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
        k32.CloseHandle.argtypes = [wt.HANDLE]
        _WIN_API = (ct, k32, psapi, PMC)
    return _WIN_API


def _win_process_memory(pid: int | None) -> dict:
    ct, k32, psapi, PMC = _win_api()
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


def deep_sizeof(obj, _seen=None) -> int:
    """`sys.getsizeof` summed over a tree of dicts, lists, tuples, sets and scalars (numpy arrays count their
    `nbytes`). Shared objects are counted once. For the Python-object parts of the index, which no component
    reports in bytes."""
    seen = _seen if _seen is not None else set()
    total = 0
    stack = [obj]
    while stack:
        v = stack.pop()
        if id(v) in seen:
            continue
        seen.add(id(v))
        nb = getattr(v, "nbytes", None)
        if isinstance(nb, int) and hasattr(v, "dtype"):
            total += nb
            continue
        nb = getattr(v, "ledger_nbytes", None)   # array-backed tables (`native_pages.EntryTable`)
        if isinstance(nb, int):
            total += sys.getsizeof(v) + nb
            continue
        total += sys.getsizeof(v)
        if isinstance(v, dict):
            stack.extend(v.keys())
            stack.extend(v.values())
        elif isinstance(v, (list, tuple, set, frozenset)):
            stack.extend(v)
    return total


def _set_bytes(sets: dict) -> int:
    """Model of a dict of sets of Python ints: each set's own size + 32 bytes per element + the dict."""
    return sys.getsizeof(sets) + sum(sys.getsizeof(v) + 32 * len(v) for v in list(sets.values()))


def register_router(ledger: "Ledger | None", router) -> dict:
    """Lines the tile routers do not report themselves (review WP4.2):

    * ``index``: the parsed manifest's Python objects beyond the manifest file size (the ``skeleton`` line
      counts the file size), and the native page index lists of `QueryPages` (pages, v1 and v2 snap blocks,
      transit entries); both are fixed after load, so they are measured once (model(getsizeof));
    * ``path_check``: a gauge of `PathGuard`'s per-tile transition-key sets, which grow with the tiles routes
      touch; the tile bytes it reads are already in this line through its `TileCache`.

    Returns the measured parts (also when `ledger` is None)."""
    store = getattr(router, "store", None)
    parts = {}
    if store is not None:
        try:
            manifest_file = (store.root / "manifest.json").stat().st_size
        except OSError:
            manifest_file = 0
        parsed = deep_sizeof(getattr(store, "tiles", None))
        parts["manifest_parsed"] = parsed
        parts["manifest_file"] = manifest_file
        parts["manifest_excess"] = max(0, parsed - manifest_file)
    prepared = getattr(router, "prepared", None)
    if prepared is not None:
        seen: set = set()
        parts["native_index"] = sum(deep_sizeof(getattr(prepared, k, None), seen)
                                    for k in ("pages", "snap_entries", "snap_entries_v2", "transit_entries"))
    if ledger is not None:
        key = id(router)
        ledger.set("index", (key, "manifest"), parts.get("manifest_excess", 0), basis="model(getsizeof)")
        # thread routers share their owner's index tables: one line per set of tables, so it is counted once
        native_key = (id(getattr(prepared, "pages", None)), "native") if prepared is not None else (key, "native")
        ledger.set("index", native_key, parts.get("native_index", 0), basis="model(getsizeof)")
        guard = getattr(router, "path_guard", None)
        if guard is not None:
            def x_keys() -> int:   # since review WP2.3 the sets live only inside one check: nothing persists
                sets = getattr(getattr(guard, "_checker", None), "_x_keys", None)
                return _set_bytes(sets) if sets is not None else 0
            ledger.gauge("path_check", (key, "x_keys"), x_keys, basis="model(getsizeof+32 B/int)")
    return parts
