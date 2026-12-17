"""Host facts every measurement report carries: commit, host, OS/kernel, CPU, RAM, disk class."""
from __future__ import annotations

import json
import os
import platform
import socket
import subprocess
import sys
from pathlib import Path


def _run(argv, cwd=None, timeout=20) -> str | None:
    try:
        p = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout.strip() if p.returncode == 0 else None


def commit_info(repo: Path | None = None) -> dict:
    repo = repo or Path(__file__).resolve().parents[2]
    sha = _run(["git", "rev-parse", "HEAD"], cwd=repo)
    if not sha:
        from .. import __version__
        return {"commit": None, "version": __version__, "note": "not a git checkout"}
    dirty = _run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=repo)
    return {"commit": sha, "dirty": bool(dirty), "branch": _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo)}


def _linux_disk(path: Path) -> dict:
    try:
        dev = os.stat(path).st_dev
    except OSError:
        return {"class": "unknown"}
    major, minor = os.major(dev), os.minor(dev)
    sysdev = Path(f"/sys/dev/block/{major}:{minor}")
    try:
        real = sysdev.resolve()
    except OSError:
        return {"class": "unknown", "device": f"{major}:{minor}"}
    queue = real / "queue"
    if not queue.exists():
        queue = real.parent / "queue"  # a partition: the queue belongs to the whole disk
    rot = (queue / "rotational").read_text().strip() if (queue / "rotational").exists() else None
    name = real.parent.name if not (real / "queue").exists() else real.name
    cls = "unknown" if rot is None else ("hdd" if rot == "1" else ("nvme-ssd" if name.startswith("nvme") else "ssd"))
    model = None
    for cand in (real / "device" / "model", real.parent / "device" / "model"):
        if cand.exists():
            model = cand.read_text().strip()
            break
    return {"class": cls, "device": name, "rotational": rot, "model": model,
            "note": "virtual disks on cloud runners report their backing class, not real throughput"}


def _windows_disk(path: Path) -> dict:
    drive = (Path(path).resolve().drive or "C:").rstrip(":\\")
    ps = (f"$n=(Get-Partition -DriveLetter {drive} | Get-Disk).Number;"
          f"Get-PhysicalDisk | Where-Object DeviceId -eq $n | Select-Object FriendlyName,MediaType,BusType "
          f"| ConvertTo-Json -Compress")
    out = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], timeout=30)
    try:
        d = json.loads(out) if out else None
    except ValueError:
        d = None
    if not d:
        return {"class": "unknown", "drive": drive}
    if isinstance(d, list):
        d = d[0]
    media, bus = str(d.get("MediaType")), str(d.get("BusType"))
    media = {"3": "HDD", "4": "SSD", "0": "Unspecified"}.get(media, media)
    bus = {"17": "NVMe", "11": "SATA", "7": "USB", "10": "SAS"}.get(bus, bus)
    cls = "nvme-ssd" if bus == "NVMe" else ("ssd" if media == "SSD" else ("hdd" if media == "HDD" else "unknown"))
    return {"class": cls, "drive": drive, "model": d.get("FriendlyName"), "media": media, "bus": bus}


def disk_class(path: Path) -> dict:
    if sys.platform == "win32":
        return _windows_disk(path)
    if sys.platform.startswith("linux"):
        return _linux_disk(path)
    return {"class": "unknown"}


def _meminfo() -> dict:
    if sys.platform == "win32":
        import ctypes as ct

        class MS(ct.Structure):
            _fields_ = [("dwLength", ct.c_ulong), ("dwMemoryLoad", ct.c_ulong), ("ullTotalPhys", ct.c_uint64),
                        ("ullAvailPhys", ct.c_uint64), ("ullTotalPageFile", ct.c_uint64),
                        ("ullAvailPageFile", ct.c_uint64), ("ullTotalVirtual", ct.c_uint64),
                        ("ullAvailVirtual", ct.c_uint64), ("ullAvailExtendedVirtual", ct.c_uint64)]
        m = MS()
        m.dwLength = ct.sizeof(MS)
        if ct.windll.kernel32.GlobalMemoryStatusEx(ct.byref(m)):
            return {"ram_total": m.ullTotalPhys, "ram_available": m.ullAvailPhys,
                    "commit_limit": m.ullTotalPageFile, "commit_available": m.ullAvailPageFile}
        return {}
    out = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            k, _, v = line.partition(":")
            if k in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
                out[{"MemTotal": "ram_total", "MemAvailable": "ram_available", "SwapTotal": "swap_total",
                     "SwapFree": "swap_free"}[k]] = int(v.split()[0]) * 1024
    except OSError:
        pass
    return out


def _cpu_model() -> str | None:
    if sys.platform.startswith("linux"):
        try:
            for line in Path("/proc/cpuinfo").read_text().splitlines():
                if line.startswith("model name"):
                    return line.split(":", 1)[1].strip()
        except OSError:
            return None
    if sys.platform == "win32":
        out = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                    "(Get-CimInstance Win32_Processor | Select-Object -First 1).Name"], timeout=30)
        if out:
            return out
    return platform.processor() or None


def host_report(data_path: Path | None = None, *, disk_label: str | None = None) -> dict:
    """`hostname` is reported as a short hash only, so reports can be published without naming machines."""
    import hashlib
    rep = {
        "host_id": hashlib.sha256(socket.gethostname().encode()).hexdigest()[:12],
        "os": platform.system(), "os_release": platform.release(), "os_version": platform.version(),
        "kernel": platform.release() if sys.platform.startswith("linux") else None,
        "platform": platform.platform(), "machine": platform.machine(), "python": platform.python_version(),
        "cpu_model": _cpu_model(), "logical_cpus": os.cpu_count(),
        "ci": {k: os.environ[k] for k in ("GITHUB_ACTIONS", "RUNNER_OS", "RUNNER_NAME", "GITHUB_RUN_ID")
               if k in os.environ},
        **_meminfo(),
        **commit_info(),
    }
    rep["disk"] = disk_class(data_path or Path.cwd())
    if disk_label:
        rep["disk"]["label"] = disk_label
    return rep
