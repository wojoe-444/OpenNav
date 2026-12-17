"""Windows proxy meter: run a workload in a Job Object with a memory limit and a 2-CPU cap.

**This is not a cgroup and never qualifies for a gate.** It is the Windows analogue used on the dev host so
local runs are *enforced* (allocation beyond the limit fails inside the workload) rather than merely observed:

* memory: `JOB_OBJECT_LIMIT_JOB_MEMORY` caps the job's **committed private memory** summed over all its
  processes. Unlike cgroup `memory.max` it does not charge file cache or mapped file pages, and it charges
  commit even if never touched. A breach fails the allocation (Python: `MemoryError`) instead of an OOM kill;
  the job reports `JOB_OBJECT_MSG_JOB_MEMORY_LIMIT`, counted as `memory_limit_hits`.
* CPU: an affinity mask of N logical CPUs (default) or a hard rate cap of N/total CPUs.
* peak: `PeakJobMemoryUsed` (exact, kernel-tracked peak of job commit) and a 10 Hz sampled sum of the
  processes' working sets (approximate; short spikes between samples are missed). Measured on Windows 11:
  after a limit hit, `PeakJobMemoryUsed` includes the size of the *rejected* request, so it can exceed the
  limit; a run with `memory_limit_hits > 0` has failed anyway.
"""
from __future__ import annotations

import ctypes as ct
import os
import subprocess
import threading
import time
from ctypes import wintypes as wt

JOB_OBJECT_LIMIT_AFFINITY = 0x10
JOB_OBJECT_LIMIT_JOB_MEMORY = 0x200
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
CREATE_SUSPENDED = 0x4
MSG_NAMES = {1: "end_of_job_time", 2: "end_of_process_time", 3: "active_process_limit", 4: "active_process_zero",
             6: "new_process", 7: "exit_process", 8: "abnormal_exit_process", 9: "process_memory_limit",
             10: "job_memory_limit", 11: "notification_limit", 12: "job_cycle_time_limit", 13: "silo_terminated"}


class _Basic(ct.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ct.c_int64), ("PerJobUserTimeLimit", ct.c_int64),
                ("LimitFlags", wt.DWORD), ("MinimumWorkingSetSize", ct.c_size_t),
                ("MaximumWorkingSetSize", ct.c_size_t), ("ActiveProcessLimit", wt.DWORD),
                ("Affinity", ct.c_size_t), ("PriorityClass", wt.DWORD), ("SchedulingClass", wt.DWORD)]


class _IO(ct.Structure):
    _fields_ = [(n, ct.c_uint64) for n in ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                                           "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]


class _Extended(ct.Structure):
    _fields_ = [("BasicLimitInformation", _Basic), ("IoInfo", _IO), ("ProcessMemoryLimit", ct.c_size_t),
                ("JobMemoryLimit", ct.c_size_t), ("PeakProcessMemoryUsed", ct.c_size_t),
                ("PeakJobMemoryUsed", ct.c_size_t)]


class _Accounting(ct.Structure):
    _fields_ = [("TotalUserTime", ct.c_int64), ("TotalKernelTime", ct.c_int64),
                ("ThisPeriodTotalUserTime", ct.c_int64), ("ThisPeriodTotalKernelTime", ct.c_int64),
                ("TotalPageFaultCount", wt.DWORD), ("TotalProcesses", wt.DWORD), ("ActiveProcesses", wt.DWORD),
                ("TotalTerminatedProcesses", wt.DWORD)]


class _CpuRate(ct.Structure):
    _fields_ = [("ControlFlags", wt.DWORD), ("CpuRate", wt.DWORD)]


class _Port(ct.Structure):
    _fields_ = [("CompletionKey", ct.c_void_p), ("CompletionPort", wt.HANDLE)]


class _MemUsage(ct.Structure):
    _fields_ = [("JobMemory", ct.c_uint64), ("PeakJobMemoryUsed", ct.c_uint64)]


def _api():
    k32 = ct.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wt.HANDLE
    k32.CreateJobObjectW.argtypes = [ct.c_void_p, wt.LPCWSTR]
    k32.SetInformationJobObject.argtypes = [wt.HANDLE, ct.c_int, ct.c_void_p, wt.DWORD]
    k32.QueryInformationJobObject.argtypes = [wt.HANDLE, ct.c_int, ct.c_void_p, wt.DWORD, ct.c_void_p]
    k32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
    k32.CreateIoCompletionPort.restype = wt.HANDLE
    k32.CreateIoCompletionPort.argtypes = [wt.HANDLE, wt.HANDLE, ct.c_size_t, wt.DWORD]
    k32.GetQueuedCompletionStatus.argtypes = [wt.HANDLE, ct.POINTER(wt.DWORD), ct.POINTER(ct.c_size_t),
                                              ct.POINTER(ct.c_void_p), wt.DWORD]
    k32.CloseHandle.argtypes = [wt.HANDLE]
    k32.GetProcessAffinityMask.argtypes = [wt.HANDLE, ct.POINTER(ct.c_size_t), ct.POINTER(ct.c_size_t)]
    k32.GetCurrentProcess.restype = wt.HANDLE
    k32.TerminateJobObject.argtypes = [wt.HANDLE, wt.UINT]
    nt = ct.WinDLL("ntdll")
    nt.NtResumeProcess.argtypes = [wt.HANDLE]
    return k32, nt


def _err(what):
    raise OSError(ct.get_last_error(), f"{what} failed (WinError {ct.get_last_error()})")


def _mask_first(mask: int, n: int) -> int:
    out, bit = 0, 0
    while n and mask >> bit:
        if mask >> bit & 1:
            out |= 1 << bit
            n -= 1
        bit += 1
    return out if not n else 0


def _limit_problems(read: int, wanted: int, ext, meter) -> list[str]:
    """Windows rounds the job limit down to whole pages; anything else is a failure to enforce."""
    out = []
    if not (wanted - 65536 < read <= wanted):
        out.append(f"job memory limit read back as {read}, wanted {wanted}")
    if not ext.BasicLimitInformation.LimitFlags & JOB_OBJECT_LIMIT_JOB_MEMORY:
        out.append("JOB_OBJECT_LIMIT_JOB_MEMORY not set")
    if meter.cpu_mode == "affinity" and bin(int(ext.BasicLimitInformation.Affinity)).count("1") > meter.cpus:
        out.append("affinity mask wider than the CPU limit")
    return out


class JobObjectMeter:
    kind = "windows-job-object"
    qualifying = False

    def __init__(self, memory_max: int, cpus: int = 2, *, cpu_mode: str = "affinity", sample_hz: float = 10.0):
        if cpu_mode not in ("affinity", "rate"):
            raise ValueError("cpu_mode must be 'affinity' or 'rate'")
        self.memory_max, self.cpus, self.cpu_mode = int(memory_max), int(cpus), cpu_mode
        self.interval = 1.0 / sample_hz
        self.k32, self.nt = _api()
        self.job = self.port = None
        self.messages: dict[str, int] = {}
        self.samples = 0
        self.max_commit_sample = 0
        self.max_ws_sum = 0
        self.max_process_peak_ws = 0
        self.affinity = None
        self.cpu_rate = None
        self.sync_dir = None
        self.steady = None
        self._stop = threading.Event()

    def setup(self):
        k = self.k32
        self.job = k.CreateJobObjectW(None, None) or _err("CreateJobObject")
        info = _Extended()
        flags = JOB_OBJECT_LIMIT_JOB_MEMORY | JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if self.cpu_mode == "affinity":
            pm, sm = ct.c_size_t(), ct.c_size_t()
            k.GetProcessAffinityMask(k.GetCurrentProcess(), ct.byref(pm), ct.byref(sm)) or _err("GetProcessAffinityMask")
            self.affinity = _mask_first(pm.value, self.cpus)
            if not self.affinity:
                raise RuntimeError(f"fewer than {self.cpus} CPUs available for affinity")
            info.BasicLimitInformation.Affinity = self.affinity
            flags |= JOB_OBJECT_LIMIT_AFFINITY
        info.BasicLimitInformation.LimitFlags = flags
        info.JobMemoryLimit = self.memory_max
        k.SetInformationJobObject(self.job, 9, ct.byref(info), ct.sizeof(info)) or _err("SetInformationJobObject")
        if self.cpu_mode == "rate":
            rate = _CpuRate(0x1 | 0x4, max(1, min(10000, round(10000 * self.cpus / (os.cpu_count() or 1)))))
            k.SetInformationJobObject(self.job, 15, ct.byref(rate), ct.sizeof(rate)) or _err("cpu rate")
            self.cpu_rate = rate.CpuRate
        self.port = k.CreateIoCompletionPort(wt.HANDLE(-1), None, 0, 1) or _err("CreateIoCompletionPort")
        assoc = _Port(None, self.port)
        k.SetInformationJobObject(self.job, 7, ct.byref(assoc), ct.sizeof(assoc)) or _err("completion port")

    # ------------------------------------------------------------ sampling
    def _drain_messages(self, until_idle: float = 0.0):
        """Read queued job notifications. With `until_idle`, keep waiting (up to that many seconds) for the
        job's `active_process_zero`: notifications are posted asynchronously and can trail the exit."""
        n, key, ov = wt.DWORD(), ct.c_size_t(), ct.c_void_p()
        end = time.monotonic() + until_idle
        while True:
            wait = 0 if not until_idle else max(0, int((end - time.monotonic()) * 1000))
            if not self.k32.GetQueuedCompletionStatus(self.port, ct.byref(n), ct.byref(key), ct.byref(ov), wait):
                return
            name = MSG_NAMES.get(n.value, f"msg_{n.value}")
            self.messages[name] = self.messages.get(name, 0) + 1
            if until_idle and name == "active_process_zero":
                until_idle = 0.0

    def _pids(self) -> list[int]:
        class _List(ct.Structure):
            _fields_ = [("Assigned", wt.DWORD), ("InList", wt.DWORD), ("Ids", ct.c_size_t * 256)]
        lst = _List()
        if not self.k32.QueryInformationJobObject(self.job, 3, ct.byref(lst), ct.sizeof(lst), None):
            return []
        return [int(lst.Ids[i]) for i in range(lst.InList)]

    def _job_memory(self) -> int | None:
        m = _MemUsage()
        if self.k32.QueryInformationJobObject(self.job, 28, ct.byref(m), ct.sizeof(m), None):
            return int(m.JobMemory)
        return None

    def _check_steady(self):
        if self.sync_dir is None or self.steady is not None or not (self.sync_dir / "steady.json").exists():
            return
        from .ledger import process_memory
        jm = self._job_memory()
        pids = self._pids()
        commit = sum(process_memory(p).get("PrivateUsage", 0) for p in pids)
        self.steady = {"job_memory": jm, "sum_private_usage": commit, "processes": len(pids),
                       "comparable_bytes": jm if jm is not None else commit,
                       "comparable_source": "job commit (JobMemory) after warm-up",
                       "t": round(time.monotonic() - self._t0, 3)}
        (self.sync_dir / "steady.ack").write_text("1")

    def _sample(self):
        from .ledger import process_memory
        self._check_steady()
        self.samples += 1
        ws = commit = 0
        for pid in self._pids():
            pm = process_memory(pid)
            ws += pm.get("WorkingSetSize", 0)
            commit += pm.get("PrivateUsage", 0)
            self.max_process_peak_ws = max(self.max_process_peak_ws, pm.get("PeakWorkingSetSize", 0))
        jm = self._job_memory()
        self.max_commit_sample = max(self.max_commit_sample, jm if jm is not None else commit)
        self.max_ws_sum = max(self.max_ws_sum, ws)
        self._drain_messages()

    def _sample_loop(self):
        while not self._stop.wait(self.interval):
            self._sample()

    # ------------------------------------------------------------ run
    def run(self, argv: list[str], *, env=None, cwd=None, stdout=None, stderr=None, timeout=None,
            sync_dir=None) -> dict:
        from pathlib import Path
        if self.job is None:
            self.setup()
        self.sync_dir = Path(sync_dir) if sync_dir else None
        t0 = self._t0 = time.monotonic()
        proc = subprocess.Popen(argv, env=env, cwd=cwd, stdout=stdout, stderr=stderr, creationflags=CREATE_SUSPENDED)
        handle = wt.HANDLE(int(proc._handle))
        if not self.k32.AssignProcessToJobObject(self.job, handle):
            proc.kill()
            _err("AssignProcessToJobObject")
        if self.nt.NtResumeProcess(handle) != 0:
            proc.kill()
            raise OSError("NtResumeProcess failed")
        sampler = threading.Thread(target=self._sample_loop, daemon=True)
        sampler.start()
        timed_out = False
        try:
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            self.k32.TerminateJobObject(self.job, 1)
            rc = proc.wait()
        wall = time.monotonic() - t0
        self._stop.set()
        sampler.join()
        # children of the workload may outlive it briefly; let the job drain before reading totals
        acc = _Accounting()
        for _ in range(100):
            self.k32.QueryInformationJobObject(self.job, 1, ct.byref(acc), ct.sizeof(acc), None)
            if acc.ActiveProcesses == 0:
                break
            self._sample()
            time.sleep(0.05)
        self._drain_messages(until_idle=3.0)
        ext = _Extended()
        self.k32.QueryInformationJobObject(self.job, 9, ct.byref(ext), ct.sizeof(ext), None)
        cpu_s = (acc.TotalUserTime + acc.TotalKernelTime) / 1e7
        hits = self.messages.get("job_memory_limit", 0) + self.messages.get("process_memory_limit", 0)
        return {
            "meter": self.kind, "qualifying": False,
            "label": "Windows Job Object proxy (NOT a cgroup; commit-based limit, file cache not charged)",
            "limits_requested": {"memory_max": self.memory_max, "cpus": self.cpus, "cpu_mode": self.cpu_mode},
            "limits_read_back": {"job_memory_limit": int(ext.JobMemoryLimit),
                                 "limit_flags": hex(ext.BasicLimitInformation.LimitFlags),
                                 "affinity_mask": hex(ext.BasicLimitInformation.Affinity) if self.affinity else None,
                                 "cpu_rate_per_10000": self.cpu_rate},
            "limit_problems": _limit_problems(int(ext.JobMemoryLimit), self.memory_max, ext, self),
            "returncode": rc, "timed_out": timed_out, "wall_s": round(wall, 3),
            "peak_bytes": int(ext.PeakJobMemoryUsed), "peak_source": "PeakJobMemoryUsed (job commit, kernel-tracked)",
            "comparable_peak_bytes": int(ext.PeakJobMemoryUsed),
            "comparable_source": "PeakJobMemoryUsed (private commit of all job processes)",
            "peak_process_commit": int(ext.PeakProcessMemoryUsed),
            "sampled_peak_commit": self.max_commit_sample, "sampled_peak_working_set_sum": self.max_ws_sum,
            "max_process_peak_working_set": self.max_process_peak_ws, "steady": self.steady,
            "samples": self.samples, "sample_hz": round(1 / self.interval, 1),
            "oom_kills": None, "memory_limit_hits": hits, "job_messages": dict(self.messages),
            "processes": int(acc.TotalProcesses), "abnormal_exits": self.messages.get("abnormal_exit_process", 0),
            "cpu_seconds": round(cpu_s, 3), "avg_cpus": round(cpu_s / wall, 3) if wall else None,
        }

    def cleanup(self):
        for h in (self.job, self.port):
            if h:
                self.k32.CloseHandle(h)
        self.job = self.port = None
