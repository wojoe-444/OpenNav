"""Offline, tile-paged routing backend (docs/national-tiles.md, issue #57; usage: docs/tile-usage.md).

    from opennav.tiles import build_tiles_from_parquet, TileStore, TileRouter
    build_tiles_from_parquet("segments.parquet", "pkg/")          # in memory, metro-size
    build_tiles_streaming("segments.parquet", "pkg/", workers=16)  # same bytes, bounded memory, all cores
    router = TileRouter(TileStore("pkg/"), cache_bytes=50_000_000)
    r = router.route((lat, lon), (lat, lon), departure)      # distance_m, duration_s, edge keys

A read-only prototype beside the monolithic engine, which it never modifies and which is its oracle.
"""
from .keys import (NoRouteError, SearchLimitError, SnapError, TileError, TileIntegrityError, TileMismatchError,
                   edge_key, morton, piece_key)
from .store import TileCache, TileStore

# Everything else loads on first access (PEP 562), so `from opennav.tiles import TileStore` in a batch worker does
# not import the builders (pyarrow, the monolithic engine) or the parity checker (design 8: lean runtime).
_LAZY = {
    "PathViolationError": "allowed",
    "build_tiles": "build", "build_tiles_from_parquet": "build",
    "check_build_parity": "parity", "parity_ok": "parity",
    "EdgeList": "router", "TileRoute": "router", "TileRouter": "router", "TileSnap": "router",
    "build_tiles_streaming": "stream",
}

__all__ = ["build_tiles", "build_tiles_from_parquet", "build_tiles_streaming", "TileStore", "TileCache", "TileRouter", "TileRoute",
           "TileSnap", "check_build_parity", "parity_ok", "edge_key", "piece_key", "morton", "TileError",
           "TileIntegrityError", "TileMismatchError", "SnapError", "NoRouteError", "SearchLimitError", "PathViolationError",
           "EdgeList"]


def __getattr__(name: str):
    module = _LAZY.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module
    value = getattr(import_module(f".{module}", __name__), name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(_LAZY))
