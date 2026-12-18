"""Page-cache-bounded reads of package files (docs/national-tiles.md section 8.3).

A cgroup v2 charges clean file pages to the group that first read them, so `memory.peak` includes the page
cache of every tile, page, transit core and snap block a run has read, until the kernel reclaims it at the
limit. Our readers already copy what they read into private buffers that the `Ledger` counts (`tile_cache`,
`pages`, `snap_index`, `overlay`), so the cached copy is redundant. `BoundedReader` makes that explicit:

* it opens the file with ``posix_fadvise(POSIX_FADV_RANDOM)``, so the kernel reads only the requested range
  (no readahead window left behind in the cache);
* every read is one ``pread`` of exactly the requested bytes into a fresh ``bytes`` object, owned by the
  caller and counted by the caller's ledger line;
* right after the read it issues ``posix_fadvise(POSIX_FADV_DONTNEED)`` over the page-aligned range, which
  drops the clean pages it just brought in.

So the charged file cache of a reader is bounded by one read in flight (the largest page, about 1-2 MB on
Atlanta), not by the package size. Pages mapped by somebody else are never dropped by the kernel, and
another reader of the same range just reads it again from disk: dropping costs I/O, never correctness.

Where ``os.posix_fadvise`` does not exist (Windows, macOS) the reader is a plain unbuffered
``seek`` + ``read``: identical bytes, no cache control. On Windows that is deliberate: the system file cache
is not charged to a Job Object's committed memory, which is what `JobObjectMeter` measures, so there is
nothing to bound there.

``OPENNAV_FILE_CACHE=keep`` turns the dropping off (ordinary cached reads, for A/B measurements).
"""
from __future__ import annotations

import os
import threading
from pathlib import Path

HAVE_FADVISE = hasattr(os, "posix_fadvise") and hasattr(os, "POSIX_FADV_DONTNEED")
_PAGE = 4096
try:
    _PAGE = int(os.sysconf("SC_PAGE_SIZE"))
except (AttributeError, ValueError, OSError):
    pass
_HAVE_PREAD = hasattr(os, "pread")

#: process-wide counters, reported by the measurement workload. Updated under `_COUNT_LOCK`: readers in several
#: threads (thread routers, WP2.2) would otherwise lose increments (`+=` on a dict item is not atomic).
STATS = {"reads": 0, "bytes": 0, "drops": 0, "drop_errors": 0}
_COUNT_LOCK = threading.Lock()
#: the same reads by file kind (`file_kind`): {kind: [reads, bytes]}. Which files a run reads (pages, transit,
#: snap blocks, package tiles for the path check, ...), so G8's bytes per trip can be attributed.
BY_FILE: dict = {}


def file_kind(path) -> str:
    """`pages.bin`, `snap.bin`, ... for sidecar files; `tile` for package tiles (`*.otile`); `snap_order` for the
    per-tile snap-order files (`snap_order/NNNNN.u32`); another per-tile file `NNNNN.ext` as `*.ext`."""
    path = Path(path)
    if path.suffix == ".otile":
        return "tile"
    if path.suffix == ".u32":
        return "snap_order"
    return f"*{path.suffix}" if path.stem.isdigit() else path.name


def snapshot() -> tuple[dict, dict]:
    """Consistent copies of (`STATS`, `BY_FILE`), taken under the counter lock."""
    with _COUNT_LOCK:
        return dict(STATS), {k: list(v) for k, v in BY_FILE.items()}


def by_file_since(before: dict) -> dict:
    """`BY_FILE` minus an earlier copy of it (`{k: list(v) for k, v in BY_FILE.items()}`): {kind: {reads, bytes}}."""
    out = {}
    with _COUNT_LOCK:
        now = [(kind, list(v)) for kind, v in BY_FILE.items()]
    for kind, (reads, size) in now:
        r0, b0 = before.get(kind, (0, 0))
        if reads - r0:
            out[kind] = {"reads": reads - r0, "bytes": size - b0}
    return out


def count_reads(kind: str, reads: int, nbytes: int, drops: int = 0) -> None:
    """Count reads made outside `BoundedReader` (the native chunk store, `native/src/chunks.rs`, which reads with
    the same policy) as `BoundedReader` counts its own: process totals and by file kind."""
    with _COUNT_LOCK:
        STATS["reads"] += reads
        STATS["bytes"] += nbytes
        STATS["drops"] += drops
        count = BY_FILE.setdefault(kind, [0, 0])
        count[0] += reads
        count[1] += nbytes


def drop_enabled() -> bool:
    """True when reads drop their file pages afterwards (Linux and other fadvise platforms, unless
    ``OPENNAV_FILE_CACHE=keep``)."""
    return HAVE_FADVISE and os.environ.get("OPENNAV_FILE_CACHE", "drop").strip().lower() != "keep"


def policy() -> str:
    if not HAVE_FADVISE:
        return "no-op (no posix_fadvise on this platform)"
    return "pread + fadvise(DONTNEED)" if drop_enabled() else "kept (OPENNAV_FILE_CACHE=keep)"


def drop_range(fd: int, offset: int, size: int) -> None:
    """Drop the clean cached pages of [offset, offset + size) of an open file, rounded out to whole pages
    (the kernel only drops pages wholly inside the range). A no-op without fadvise."""
    if not HAVE_FADVISE or size <= 0:
        return
    start = offset - offset % _PAGE
    end = offset + size
    end += (-end) % _PAGE
    try:
        os.posix_fadvise(fd, start, end - start, os.POSIX_FADV_DONTNEED)
        key = "drops"
    except OSError:
        key = "drop_errors"
    with _COUNT_LOCK:
        STATS[key] += 1


def drop_file(path) -> None:
    """Drop every clean cached page of a file we no longer read (e.g. a whole-file read)."""
    if not drop_enabled():
        return
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        return
    try:
        drop_range(fd, 0, os.fstat(fd).st_size)
    finally:
        os.close(fd)


class BoundedReader:
    """A read-only file with the `seek`/`read`/`tell`/`close` subset our readers use, plus `read_at`.

    Not thread-safe (one position): share it under a lock, as `PackedTileStore` does."""

    def __init__(self, path, drop: bool | None = None):
        self.path = Path(path)
        self.drop = drop_enabled() if drop is None else (bool(drop) and HAVE_FADVISE)
        with _COUNT_LOCK:
            self._count = BY_FILE.setdefault(file_kind(self.path), [0, 0])
        self._fd = os.open(self.path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_CLOEXEC", 0))
        self._pos = 0
        if self.drop:
            try:
                os.posix_fadvise(self._fd, 0, 0, os.POSIX_FADV_RANDOM)
            except OSError:
                pass

    @property
    def closed(self) -> bool:
        return self._fd < 0

    def fileno(self) -> int:
        return self._fd

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == 0:
            self._pos = int(offset)
        elif whence == 1:
            self._pos += int(offset)
        elif whence == 2:
            self._pos = os.fstat(self._fd).st_size + int(offset)
        else:
            raise ValueError("invalid whence")
        return self._pos

    def tell(self) -> int:
        return self._pos

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            size = max(0, os.fstat(self._fd).st_size - self._pos)
        data = self.read_at(self._pos, size)
        self._pos += len(data)
        return data

    def read_at(self, offset: int, size: int) -> bytes:
        """Exactly `size` bytes at `offset`, or fewer at end of file."""
        if self._fd < 0:
            raise ValueError(f"{self.path}: read from a closed file")
        parts = []
        got = 0
        while got < size:
            if _HAVE_PREAD:
                b = os.pread(self._fd, size - got, offset + got)
            else:
                os.lseek(self._fd, offset + got, os.SEEK_SET)
                b = os.read(self._fd, size - got)
            if not b:
                break
            parts.append(b)
            got += len(b)
        data = parts[0] if len(parts) == 1 else b"".join(parts)
        with _COUNT_LOCK:
            STATS["reads"] += 1
            STATS["bytes"] += len(data)
            count = self._count
            count[0] += 1
            count[1] += len(data)
        if self.drop:
            drop_range(self._fd, offset, size)
        return data

    def close(self) -> None:
        if self._fd >= 0:
            fd, self._fd = self._fd, -1
            os.close(fd)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def __del__(self):
        try:
            self.close()
        except Exception:  # noqa: BLE001 - interpreter shutdown
            pass


def read_file(path) -> bytes:
    """The whole file, read through a `BoundedReader` (its pages are dropped afterwards)."""
    with BoundedReader(path) as r:
        return r.read()
