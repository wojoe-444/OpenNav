"""python -m opennav.tiles build SEGMENTS.parquet OUT_DIR [--tile-edges N] | verify PKG_DIR"""
from __future__ import annotations

import argparse
import sys

from .build import build_tiles_from_parquet
from .keys import TileError
from .store import TileStore


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m opennav.tiles")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="build a tile package from a local segments parquet (no network)")
    b.add_argument("parquet")
    b.add_argument("out")
    b.add_argument("--tile-edges", type=int, default=15000)
    v = sub.add_parser("verify", help="check the manifest hash chain and every tile's SHA-256 (offline)")
    v.add_argument("package")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "build":
            m = build_tiles_from_parquet(a.parquet, a.out, tile_target_edges=a.tile_edges)
            print(f"built {m['totals']['tiles']} tiles, data_version {m['data_version']}")
        else:
            s = TileStore(a.package, verify="full")
            print(f"ok: {s.n_tiles} tiles, data_version {s.data_version}")
    except TileError as e:
        print(f"FAILED: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
