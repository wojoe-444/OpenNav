"""Exercise an installed opennav distribution without the repository on sys.path.

Run with `python -I` from outside the checkout. Flags:
  --native   the Rust extension must be bundled in this installation and answer a real query
  --no-rust  no Rust toolchain may be visible (proves the binary wheel needs none at install)
"""

import argparse
import importlib.metadata as md
import importlib.util
import json
import math
import re
import shutil
import sys
from pathlib import Path

ap = argparse.ArgumentParser()
ap.add_argument("--native", action="store_true")
ap.add_argument("--no-rust", action="store_true")
args = ap.parse_args()

import opennav  # noqa: E402
from opennav.engine.profile import Params  # noqa: E402

root = Path(opennav.__file__).resolve().parent
prefix = Path(sys.prefix).resolve()
assert root.is_relative_to(prefix), f"opennav imported from {root}, not from {prefix}"
assert json.loads((root / "engine/params.json").read_text(encoding="utf-8"))
Params.load()

viewer = root / "viewer/static"
html = (viewer / "index.html").read_text(encoding="utf-8")
assets = re.findall(r'(?:src|href)="(?:\./|/)?(assets/[^"]+)"', html)
assert any(asset.endswith(".js") for asset in assets), assets
for asset in assets:
    assert (viewer / asset).stat().st_size, asset

# Exactly one copy of the extension, inside this opennav, and no second distribution of it.
ext = sorted(p.name for p in root.iterdir() if p.name.startswith("_native.") and p.suffix in {".pyd", ".so"})
assert len(ext) <= 1, f"duplicate extension builds in {root}: {ext}"
assert importlib.util.find_spec("opennav_native") is None, \
    "the standalone opennav_native package is installed too; uninstall it (opennav bundles the extension)"
dist_files = [str(f) for f in md.distribution("opennav").files or [] if "_native" in str(f)]
if ext:
    assert any(ext[0] in f for f in dist_files), f"{ext[0]} is not owned by the opennav distribution"

from opennav import accel  # noqa: E402

if args.native:
    assert ext, f"no bundled extension in {root}"
    assert accel.available(), accel.require()
    name, path = accel.origin()
    assert name == "opennav._native", name
    assert Path(path).resolve().parent == root, path
    # A real Python -> Rust call: 4 edges, blocking the 0->1 turn forces the 0,2,3 detour.
    g = accel.Graph([0, 0, 0, 0.001], [0, 0.001, 0.002, 0.0015], [0, 1, 1, 3], [1, 2, 3, 2],
                    [100.0, 100.0, 80.0, 80.0], [0, 0, 2], [1, 2, 3])
    free = accel.Router(g, [10.0, 10.0, 40.0, 40.0], [11.0, 41.0, 40.0], [1.0, 1.0, 0.0])
    blocked = accel.Router(g, [10.0, 10.0, 40.0, 40.0], [math.inf, 41.0, 40.0], [1.0, 1.0, 0.0])
    src, dst = [(0, 0.0)], [(1, 1.0), (3, 1.0)]
    a, b = free.route(src, dst), blocked.route(src, dst)
    assert list(a.edges) == [0, 1] and math.isclose(a.distance_m, 200.0) and math.isclose(a.cost, 21.0), a
    assert list(b.edges) == [0, 2, 3] and math.isclose(b.distance_m, 260.0) and math.isclose(b.cost, 91.0), b
    try:
        blocked.route(src, [(1, 1.0)])
        raise AssertionError("expected NoRouteError")
    except accel.NoRouteError:
        pass
    print(f"native: {path} ({accel.__version__}); routes {list(a.edges)} cost {a.cost:g}, "
          f"{list(b.edges)} cost {b.cost:g}")
else:
    print(f"native: {'bundled' if ext else 'not built'}")

if args.no_rust:
    found = [t for t in ("cargo", "rustc", "rustup") if shutil.which(t)]
    assert not found, f"a Rust toolchain is visible: {found}"
    print("no Rust toolchain on PATH")

print(f"ok: opennav {md.version('opennav')} from {root}")
