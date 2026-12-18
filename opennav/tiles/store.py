"""Open and verify a tile package; read tiles through a byte-bounded LRU cache."""
from __future__ import annotations

import hashlib
import json
import os
import time
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path

import numpy as np

from ..measure.ledger import active_ledger
from .manifest import MANIFEST, manifest_hash
from .fileio import read_file
from .format import SCHEMA_VERSION, decode_tile
from .keys import TileIntegrityError, TileMismatchError, morton

_INT_FIELDS = ("bytes", "nodes", "edges", "ghosts", "arcs", "x_edges")
_FIELDS = frozenset(_INT_FIELDS + ("id", "file", "sha256", "extent", "proj_lat0"))
_HEX = frozenset("0123456789abcdef")


def _canonical(t: dict, i: int) -> bool:
    """Is manifest entry `t` (tile i) in the shape `TileTable` stores in columns, so it round-trips exactly?"""
    if not (set(t) <= _FIELDS and {"id", "file", "sha256", "extent", *_INT_FIELDS} <= set(t)):
        return False
    if t["id"] != i or type(t["id"]) is not int or any(type(t[k]) is not int or t[k] < 0 for k in _INT_FIELDS):
        return False
    sha, ext = t["sha256"], t["extent"]
    if type(sha) is not str or len(sha) != 64 or not set(sha) <= _HEX or type(t["file"]) is not str:
        return False
    if ext is not None and ext != [] and (type(ext) is not list or len(ext) != 4
                                          or any(type(v) is not float for v in ext)):
        return False
    return "proj_lat0" not in t or t["proj_lat0"] is None or type(t["proj_lat0"]) is float


class TileTable(Sequence):
    """The manifest's per-tile list, held as flat columns instead of ~1 KB of Python objects per tile (~10 MB
    per worker at national size, design 8): counts as int64, SHA-256 as 32 raw bytes, extent and `proj_lat0`
    as float64, file names only where they differ from `tiles/{id:05d}.otile`. An entry in any other shape is
    also kept as its dict (`extras`), which `table[i]` then returns; the columns are filled for every entry as far
    as its values allow. `table[i]` is a read-only mapping equal to the manifest's dict for tile i."""

    def __init__(self, tiles: list):
        n = len(tiles)
        self.n = n
        canon = [_canonical(t, i) for i, t in enumerate(tiles)]
        self.extras = {i: t for i, t in enumerate(tiles) if not canon[i]}

        def num(t, k, kind):
            v = t.get(k) if isinstance(t, dict) else None
            return v if type(v) in kind else 0
        for k in _INT_FIELDS:
            setattr(self, k, np.array([num(t, k, (int,)) for t in tiles], dtype=np.int64))
        self.sha256 = np.zeros((n, 32), dtype=np.uint8)
        self.extent = np.full((n, 4), np.nan)
        self.extent_state = np.zeros(n, dtype=np.uint8)   # 0: null, 1: [], 2: four values
        self.proj_lat0 = np.full(n, np.nan)
        self.proj_state = np.zeros(n, dtype=np.uint8)     # 0: no key, 1: null, 2: value
        names = {}
        for i, (t, c) in enumerate(zip(tiles, canon)):
            ext = t.get("extent") if isinstance(t, dict) else None
            if ext:   # as `t["extent"] or [nan] * 4` always read it
                try:
                    self.extent[i] = [float(v) for v in ext]
                except (TypeError, ValueError):
                    pass
            v = t.get("proj_lat0") if isinstance(t, dict) else None
            if type(v) in (int, float):
                self.proj_lat0[i] = v
            if not c:
                continue
            self.sha256[i] = np.frombuffer(bytes.fromhex(t["sha256"]), dtype=np.uint8)
            self.extent_state[i] = 0 if ext is None else (1 if ext == [] else 2)
            if "proj_lat0" in t:
                self.proj_state[i] = 1 if v is None else 2
            if t["file"] != f"tiles/{i:05d}.otile":
                names[i] = t["file"]
        self.names = names

    def __len__(self) -> int:
        return self.n

    def file(self, i: int) -> str:
        t = self.extras.get(i)
        if t is not None:
            return t["file"]
        return self.names.get(i) or f"tiles/{i:05d}.otile"

    def digest(self, i: int) -> bytes:
        t = self.extras.get(i)
        return bytes.fromhex(t["sha256"]) if t is not None else self.sha256[i].tobytes()

    def get_field(self, i: int, k: str):
        t = self.extras.get(i)
        if t is not None:
            return t[k]
        if k in _INT_FIELDS:
            return int(getattr(self, k)[i])
        if k == "id":
            return i
        if k == "file":
            return self.file(i)
        if k == "sha256":
            return self.sha256[i].tobytes().hex()
        if k == "extent":
            state = self.extent_state[i]
            return [float(v) for v in self.extent[i]] if state == 2 else ([] if state == 1 else None)
        if k == "proj_lat0" and self.proj_state[i]:
            return float(self.proj_lat0[i]) if self.proj_state[i] == 2 else None
        raise KeyError(k)

    def keys_of(self, i: int):
        t = self.extras.get(i)
        if t is not None:
            return list(t)
        ks = sorted(_FIELDS - {"proj_lat0"}) if not self.proj_state[i] else sorted(_FIELDS)
        return ks

    def __getitem__(self, i):
        if isinstance(i, slice):
            return [self[j] for j in range(*i.indices(self.n))]
        i = int(i)
        if not -self.n <= i < self.n:
            raise IndexError(i)
        return _TileRow(self, i % self.n)

    def nbytes(self) -> int:
        cols = sum(getattr(self, k).nbytes for k in _INT_FIELDS)
        return int(cols + self.sha256.nbytes + self.extent.nbytes + self.extent_state.nbytes + self.proj_lat0.nbytes
                   + self.proj_state.nbytes + 100 * len(self.names) + 1000 * len(self.extras))


class _TileRow(Mapping):
    """One manifest tile entry, read from `TileTable` columns on access (compares equal to the dict)."""
    __slots__ = ("_t", "_i")

    def __init__(self, table: TileTable, i: int):
        self._t, self._i = table, i

    def __getitem__(self, k):
        return self._t.get_field(self._i, k)

    def __iter__(self):
        return iter(self._t.keys_of(self._i))

    def __len__(self) -> int:
        return len(self._t.keys_of(self._i))

    def __repr__(self) -> str:
        return repr(dict(self))

    def __reduce__(self):  # pickles (e.g. to a prepare worker) as a plain dict, never as the whole table
        return (dict, (dict(self),))


class TileStore:
    """A verified package on disk. `verify`: "manifest" (hash chain, files exist, sizes match; cheap) or
    "full" (also SHA-256 of every tile). Every tile read re-checks its own SHA-256 against the manifest
    unless `check_tiles=False`, so a flipped bit fails closed at the moment of use."""

    def __init__(self, root: Path, verify: str = "manifest", check_tiles: bool = True):
        t0 = time.perf_counter()
        self.root = Path(root)
        mp = self.root / MANIFEST
        if not mp.exists():
            raise TileIntegrityError(f"{self.root}: no {MANIFEST} (incomplete package: the manifest is written last)")
        try:
            self.manifest = json.loads(mp.read_text())
        except ValueError as e:
            raise TileIntegrityError(f"{mp}: manifest is not valid JSON: {e}") from None
        m = self.manifest
        if m.get("format") != "opennav-tiles":
            raise TileIntegrityError(f"{mp}: not an opennav tile manifest")
        if m.get("schema_version") != SCHEMA_VERSION:
            raise TileIntegrityError(f"unsupported schema_version {m.get('schema_version')!r}, reader is {SCHEMA_VERSION}")
        if m.get("manifest_hash") != manifest_hash(m):
            raise TileIntegrityError("manifest hash does not verify (manifest edited or corrupt)")
        self.check_tiles = check_tiles
        self.data_version = m["data_version"]
        self._set_tiles(m)
        self.boundaries = np.array([int(b, 16) for b in m["boundaries"]], dtype=np.uint64)
        self.proj_lat0 = float(m["proj_lat0"])
        self._init_projection(m)
        self._check_files(verify)
        self.open_s = time.perf_counter() - t0

    def _set_tiles(self, m: dict) -> None:
        """Replace the manifest's parsed tile list by a `TileTable` (also as `manifest["tiles"]`, so `len()` and
        iteration still work there); the list of dicts is not kept."""
        self.tiles = m["tiles"] = TileTable(m["tiles"])
        self.tile_bytes = self.tiles.bytes
        self.tile_edges = self.tiles.edges
        # extents as an array for snapping: lat0, lat1, lon0, lon1 (NaN rows for empty tiles)
        self.extents = self.tiles.extent

    def _check_files(self, verify: str) -> None:
        """Every listed tile exists with its manifest size, and `tiles/` holds no unlisted `.otile`: one
        directory scan (sizes come from the scan: no per-file stat on Windows, one on POSIX)."""
        tiles = self.tiles
        listed = {}
        for i in range(len(tiles)):
            name = tiles.file(i)
            listed[name] = i
        sizes: dict[str, int] = {}
        try:
            with os.scandir(self.root / "tiles") as it:
                for e in it:
                    if e.name.endswith(".otile"):
                        try:
                            sizes["tiles/" + e.name] = e.stat().st_size
                        except OSError:
                            pass
        except FileNotFoundError:
            pass
        extra = sorted(Path(k).name for k in sizes if k not in listed)
        if extra:
            raise TileIntegrityError(f"tile files not listed in the manifest: {extra}")
        for name, i in listed.items():
            size = sizes.get(name)
            if size is None:  # listed somewhere other than tiles/*.otile, or missing
                p = self.root / name
                if not p.exists():
                    raise TileIntegrityError(f"missing tile file {name}")
                size = p.stat().st_size
            if size != int(tiles.bytes[i]):
                raise TileIntegrityError(f"{name}: size {size} != manifest {int(tiles.bytes[i])}")
        if verify == "full":
            for i in range(len(tiles)):
                self.read_bytes(i, check=True)

    @property
    def n_tiles(self) -> int:
        return len(self.tiles)

    def _init_projection(self, m: dict) -> None:
        """Design R5: the snap projection latitude of a query (see `proj_lat0_at`)."""
        anchors = []
        for d in m.get("traffic_domains") or []:
            if d.get("lat0") is not None and d.get("bbox") is not None:
                w, s, e, n = (float(x) for x in d["bbox"])
                anchors.append((int(d["domain"]), w, s, e, n, float(d["lat0"])))
        self.proj_anchors = sorted(anchors)
        col = self.tiles.proj_lat0     # NaN where a tile records none
        self.tile_proj_lat0 = col if np.isfinite(col).any() else None
        self.proj_rule = ("anchor-or-tile" if self.proj_anchors else "tile") if self.tile_proj_lat0 is not None \
            else ("anchor-or-package" if self.proj_anchors else "package")

    def proj_lat0_at(self, lat: float, lon: float) -> float:
        """The projection latitude the router snaps a query at (lat, lon) with (design R5, per area).

        1. Inside an anchor metro's bbox (national@1 `traffic_domains`, bounds inclusive; the lowest domain
           number if anchors overlap): that anchor's `lat0`, the median node latitude of the anchor's rows,
           which is exactly the monolithic oracle's `lat0` for a graph built from that region's download.
           So a metro snaps the same whatever else the package holds (P8).
        2. Otherwise the query's home tile's `proj_lat0` (the median latitude of its nodes, recorded per tile
           in national mode), when the package records one for that tile.
        3. Otherwise the package's `proj_lat0` (the median node latitude of the whole package: the oracle's
           value for a single-metro package, so non-national packages snap exactly as before).
        """
        for _d, w, s, e, n, lat0 in self.proj_anchors:
            if s <= lat <= n and w <= lon <= e:
                return lat0
        if self.tile_proj_lat0 is not None:
            v = self.tile_proj_lat0[self.tile_of_point(lat, lon)]
            if np.isfinite(v):
                return float(v)
        return self.proj_lat0

    def tile_of_point(self, lat: float, lon: float) -> int:
        return int(np.searchsorted(self.boundaries, morton(lat, lon)[0], side="right"))

    def read_bytes(self, tile_id: int, check: bool | None = None) -> bytes:
        name = self.tiles.file(tile_id)
        buf = read_file(self.root / name)  # page cache dropped after the read (8.3)
        if (self.check_tiles if check is None else check) and hashlib.sha256(buf).digest() != self.tiles.digest(tile_id):
            raise TileIntegrityError(f"{name}: SHA-256 does not match the manifest")
        return buf

    def load(self, tile_id: int):
        from .tile import LoadedTile  # local import: tile.py imports engine code
        buf = self.read_bytes(tile_id)
        header, cols = decode_tile(buf)
        if header["data_version"] != self.data_version or header["tile_id"] != tile_id:
            raise TileIntegrityError(f"tile {tile_id}: header (version/id) does not match the manifest")
        return LoadedTile(tile_id, header, cols, buf)

    def check_params(self, params) -> None:
        for k, v in self.manifest["traffic_geo_params"].items():
            if getattr(params, k) != v:
                raise TileMismatchError(
                    f"package was built with {k}={v} (it bakes the urban-intensity column); got {getattr(params, k)}. "
                    "Rebuild the tiles or use matching parameters.")


class TileCache:
    """LRU of loaded tiles bounded by bytes (file bytes + derived arrays), per process/worker.

    Tiles in use are pinned and never evicted; if the pinned tile alone exceeds the cap the cache
    exceeds it for that moment and counts an `over_budget` event instead of failing the query.
    Eviction is purely a memory policy: results never depend on what the cache holds."""

    def __init__(self, store: TileStore, max_bytes: int = 150_000_000, ledger=None, line: str = "tile_cache"):
        self.store = store
        self.line = line                      # the ledger line its bytes are reported on
        self.max_bytes = int(max_bytes)
        self.ledger = ledger if ledger is not None else active_ledger()  # opennav.measure.Ledger or None
        self._d: OrderedDict[int, object] = OrderedDict()
        self._pins: dict[int, int] = {}
        self.bytes = 0
        self.stats = dict(hits=0, misses=0, evictions=0, bytes_read=0, peak_bytes=0, over_budget=0)

    def __len__(self) -> int:
        return len(self._d)

    def _evict(self) -> None:
        while self.bytes > self.max_bytes:
            victim = next((k for k in self._d if not self._pins.get(k)), None)
            if victim is None:
                self.stats["over_budget"] += 1
                break
            tile = self._d.pop(victim)
            self.bytes -= tile.nbytes
            self.stats["evictions"] += 1
        if self.ledger is not None:
            self.ledger.set(self.line, id(self), self.bytes)

    def resize(self) -> None:
        """Recount after tiles grew (derived arrays) and evict if over the cap."""
        self.bytes = sum(t.nbytes for t in self._d.values())
        self.stats["peak_bytes"] = max(self.stats["peak_bytes"], self.bytes)
        if self.ledger is not None:
            self.ledger.set(self.line, id(self), self.bytes)
        self._evict()

    @contextmanager
    def acquire(self, tile_id: int):
        if tile_id in self._d:
            self._d.move_to_end(tile_id)
            self.stats["hits"] += 1
            tile = self._d[tile_id]
        else:
            self.stats["misses"] += 1
            tile = self.store.load(tile_id)
            self.stats["bytes_read"] += int(self.store.tile_bytes[tile_id])
            self._d[tile_id] = tile
            self.bytes += tile.nbytes
            if self.ledger is not None:  # before eviction: both tiles are briefly resident
                self.ledger.set(self.line, id(self), self.bytes)
        self._pins[tile_id] = self._pins.get(tile_id, 0) + 1
        self.stats["peak_bytes"] = max(self.stats["peak_bytes"], self.bytes)
        self._evict()
        try:
            yield tile
        finally:
            self._pins[tile_id] -= 1
            self.resize()
