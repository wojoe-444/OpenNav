"""python -m opennav.tiles build SEGMENTS.parquet OUT_DIR [--tile-edges N] [--profile car@1|hgv@1]
                       | build-streaming SEGMENTS OUT_DIR [--workers N] [--memory-mb MB] [--national ...]
                                       [--snap-order]
                       | verify PKG_DIR | measure ..."""
from __future__ import annotations

import argparse
import sys

from .build import build_tiles_from_parquet
from .keys import TileError
from .store import TileStore


def _anchor(s: str):
    try:
        name, box = s.split("=", 1)
        w, so, e, n = (float(x) for x in box.split(","))
    except ValueError:
        raise argparse.ArgumentTypeError("anchor must look like NAME=west,south,east,north") from None
    return name, (w, so, e, n)


def read_anchors(path) -> list:
    """Anchors from a text file: one NAME=west,south,east,north per line; blank lines and # comments skipped."""
    out = []
    with open(path, encoding="utf-8") as f:
        for ln, line in enumerate(f, 1):
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            try:
                out.append(_anchor(line))
            except argparse.ArgumentTypeError as e:
                raise SystemExit(f"{path}:{ln}: {e}") from None
    if len({n for n, _b in out}) != len(out):
        raise SystemExit(f"{path}: duplicate anchor names")
    return out


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ["measure"]:
        from ..measure.cli import main as measure_main
        return measure_main(argv[1:])
    ap = argparse.ArgumentParser(prog="python -m opennav.tiles")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("measure", help="run routes under a memory meter and write a report (docs/measurement.md)")
    b = sub.add_parser("build", help="build a tile package from a local segments parquet (no network)")
    b.add_argument("parquet")
    b.add_argument("out")
    b.add_argument("--tile-edges", type=int, default=15000)
    b.add_argument("--profile", choices=["car@1", "hgv@1"], default="car@1",
                   help="access profile of the package (hgv@1: its own edges, turn arcs, bans and node context)")
    s = sub.add_parser("build-streaming", help="same package, built in bounded memory on all cores (no network); "
                       "input: a parquet file or a directory of *.parquet")
    s.add_argument("parquet")
    s.add_argument("out")
    s.add_argument("--tile-edges", type=int, default=15000)
    s.add_argument("--workers", type=int, default=None, help="processes (default: all cores)")
    s.add_argument("--memory-mb", type=int, default=2048, help="memory budget for all processes together")
    s.add_argument("--work-dir", default=None, help="spill directory (default: OUT.work beside OUT)")
    s.add_argument("--order", choices=["canonical", "file"], default="canonical")
    s.add_argument("--traffic", choices=["global", "anchored"], default="global")
    s.add_argument("--anchor", type=_anchor, action="append", default=None, metavar="NAME=W,S,E,N")
    s.add_argument("--anchors-file", default=None, metavar="PATH",
                   help="more anchors, one NAME=W,S,E,N per line (# comments); added after any --anchor")
    s.add_argument("--national", action="store_true",
                   help="preset national@1: canonical order, anchored traffic (default anchors: opennav regions), "
                        "per-tile projection latitude")
    s.add_argument("--data-version", default=None)
    s.add_argument("--keep-work", action="store_true")
    s.add_argument("--profile", choices=["car@1", "hgv@1"], default="car@1")
    s.add_argument("--snap-order", action="store_true",
                   help="also write the snap-order sidecar (snap-order/, 4 bytes per edge): exact snap tie order, "
                        "the same files as snap.write_snap_order(build_graph(SEGMENTS)) without the graph")
    v = sub.add_parser("verify", help="check the manifest hash chain and every tile's SHA-256 (offline)")
    v.add_argument("package")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "build":
            m = build_tiles_from_parquet(a.parquet, a.out, tile_target_edges=a.tile_edges, profile=a.profile)
            print(f"built {m['totals']['tiles']} tiles, data_version {m['data_version']}")
        elif a.cmd == "build-streaming":
            from .stream import build_tiles_streaming
            if a.anchors_file:
                a.anchor = (a.anchor or []) + read_anchors(a.anchors_file)
            m = build_tiles_streaming(a.parquet, a.out, tile_target_edges=a.tile_edges, workers=a.workers,
                                      memory_mb=a.memory_mb, work_dir=a.work_dir, order=a.order, traffic=a.traffic,
                                      anchors=a.anchor, national=a.national, data_version=a.data_version,
                                      keep_work=a.keep_work, profile=a.profile,
                                      snap_order=a.snap_order)
            print(f"built {m['totals']['tiles']} tiles, data_version {m['data_version']}, "
                  f"stages {m['build_stats']['timings_s']}")
        else:
            s = TileStore(a.package, verify="full")
            print(f"ok: {s.n_tiles} tiles, data_version {s.data_version}")
    except TileError as e:
        print(f"FAILED: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
