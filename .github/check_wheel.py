"""Exercise the installed distribution without the repository on sys.path."""

import json
import re
import sys
from pathlib import Path

import opennav
from opennav.engine.profile import Params

root = Path(opennav.__file__).resolve().parent
assert root.is_relative_to(Path(sys.prefix).resolve()), root
assert json.loads((root / "engine/params.json").read_text(encoding="utf-8"))
Params.load()

viewer = root / "viewer/static"
html = (viewer / "index.html").read_text(encoding="utf-8")
assets = re.findall(r'(?:src|href)="(?:\./|/)?(assets/[^"]+)"', html)
assert any(asset.endswith(".js") for asset in assets), assets
for asset in assets:
    assert (viewer / asset).stat().st_size, asset
