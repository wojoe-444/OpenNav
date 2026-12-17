"""Open and verify a tile package; read tiles through a byte-bounded LRU cache."""
from __future__ import annotations

import json
from collections import OrderedDict
from contextlib import contextmanager
from pathlib import Path

import numpy as np

from ..measure.ledger import active_ledger
from .build import MANIFEST, manifest_hash
from .fileio import read_file
from .format import SCHEMA_VERSION, decode_tile
from .keys import TileIntegrityError, TileMismatchError, morton, sha256_bytes


class TileStore:
    """A verified package on disk. `verify`: "manifest" (hash chain, files exist, sizes match; cheap) or
    "full" (also SHA-256 of every tile). Every tile read re-checks its own SHA-256 against the manifest
    unless `check_tiles=False`, so a flipped bit fails closed at the moment of use."""

    def __init__(self, root: Path, verify: str = "manifest", check_tiles: bool = True):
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
        self.tiles = m["tiles"]
        self.boundaries = np.array([int(b, 16) for b in m["boundaries"]], dtype=np.uint64)
        self.proj_lat0 = float(m["proj_lat0"])
        extra = {p.name for p in (self.root / "tiles").glob("*.otile")} - {Path(t["file"]).name for t in self.tiles}
        if extra:
            raise TileIntegrityError(f"tile files not listed in the manifest: {sorted(extra)}")
        for t in self.tiles:
            p = self.root / t["file"]
            if not p.exists():
                raise TileIntegrityError(f"missing tile file {t['file']}")
            if p.stat().st_size != t["bytes"]:
                raise TileIntegrityError(f"{t['file']}: size {p.stat().st_size} != manifest {t['bytes']}")
            if verify == "full":
                self.read_bytes(t["id"], check=True)
        # extents as an array for snapping: lat0, lat1, lon0, lon1 (NaN rows for empty tiles)
        self.extents = np.array([t["extent"] or [np.nan] * 4 for t in self.tiles], dtype=np.float64)

    @property
    def n_tiles(self) -> int:
        return len(self.tiles)

    def tile_of_point(self, lat: float, lon: float) -> int:
        return int(np.searchsorted(self.boundaries, morton(lat, lon)[0], side="right"))

    def read_bytes(self, tile_id: int, check: bool | None = None) -> bytes:
        t = self.tiles[tile_id]
        buf = read_file(self.root / t["file"])  # page cache dropped after the read (8.3)
        if (self.check_tiles if check is None else check) and sha256_bytes(buf) != t["sha256"]:
            raise TileIntegrityError(f"{t['file']}: SHA-256 does not match the manifest")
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

    def __init__(self, store: TileStore, max_bytes: int = 150_000_000, ledger=None):
        self.store = store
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
            self.ledger.set("tile_cache", id(self), self.bytes)

    def resize(self) -> None:
        """Recount after tiles grew (derived arrays) and evict if over the cap."""
        self.bytes = sum(t.nbytes for t in self._d.values())
        self.stats["peak_bytes"] = max(self.stats["peak_bytes"], self.bytes)
        if self.ledger is not None:
            self.ledger.set("tile_cache", id(self), self.bytes)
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
            self.stats["bytes_read"] += self.store.tiles[tile_id]["bytes"]
            self._d[tile_id] = tile
            self.bytes += tile.nbytes
            if self.ledger is not None:  # before eviction: both tiles are briefly resident
                self.ledger.set("tile_cache", id(self), self.bytes)
        self._pins[tile_id] = self._pins.get(tile_id, 0) + 1
        self.stats["peak_bytes"] = max(self.stats["peak_bytes"], self.bytes)
        self._evict()
        try:
            yield tile
        finally:
            self._pins[tile_id] -= 1
            self.resize()
