"""Offline, tile-paged routing backend (docs/national-tiles.md, issue #57; usage: docs/tile-usage.md).

    from opennav.tiles import build_tiles_from_parquet, TileStore, TileRouter
    build_tiles_from_parquet("segments.parquet", "pkg/")          # in memory, metro-size
    build_tiles_streaming("segments.parquet", "pkg/", workers=16)  # same bytes, bounded memory, all cores
    router = TileRouter(TileStore("pkg/"), cache_bytes=50_000_000)
    r = router.route((lat, lon), (lat, lon), departure)      # distance_m, duration_s, edge keys

A read-only prototype beside the monolithic engine, which it never modifies and which is its oracle.
"""
from .allowed import PathViolationError
from .build import build_tiles, build_tiles_from_parquet
from .keys import (SearchLimitError, SnapError, TileError, TileIntegrityError, TileMismatchError, edge_key,
                   morton, piece_key)
from .parity import check_build_parity, parity_ok
from .router import TileRoute, TileRouter, TileSnap
from .store import TileCache, TileStore
from .stream import build_tiles_streaming

__all__ = ["build_tiles", "build_tiles_from_parquet", "build_tiles_streaming", "TileStore", "TileCache", "TileRouter", "TileRoute",
           "TileSnap", "check_build_parity", "parity_ok", "edge_key", "piece_key", "morton", "TileError",
           "TileIntegrityError", "TileMismatchError", "SnapError", "SearchLimitError", "PathViolationError"]
