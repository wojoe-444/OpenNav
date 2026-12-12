"""The shipped viewer (opennav/viewer/static) must work with no network (#68).

Static checks on the built bundle run everywhere. The browser check
(web/scripts/check-offline.mjs: headless Chrome, every request recorded, any
non-loopback request fails) runs when Node 22+ and a Chromium browser exist.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "opennav" / "viewer" / "static"
ASSETS = STATIC / "assets"
SCRIPT = ROOT / "web" / "scripts" / "check-offline.mjs"

pytestmark = pytest.mark.skipif(not (STATIC / "index.html").is_file(), reason="viewer not built")

# Hosts the offline map must never need: tile servers, style hosts, font CDNs.
REMOTE_MAP_HOSTS = ("openfreemap.org", "tile.openstreetmap.org")
FONT_AND_CDN_HOSTS = ("fonts.googleapis.com", "fonts.gstatic.com", "unpkg.com", "cdn.jsdelivr.net", "cdnjs.cloudflare.com", "api.maptiler.com", "api.mapbox.com")


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8", errors="replace")


def _eager_chunks(entry_names: list[str]) -> set[str]:
    """Chunks loaded by static imports from the given entries (dynamic import() not followed)."""
    seen: set[str] = set()
    todo = list(entry_names)
    while todo:
        name = todo.pop()
        if name in seen or not (ASSETS / name).is_file():
            continue
        seen.add(name)
        text = _read(ASSETS / name)
        todo += re.findall(r'(?:from|import)\s*"\./([\w.-]+\.js)"', text)
    return seen


def _chunk(prefix: str) -> str:
    found = sorted(p.name for p in ASSETS.glob(f"{prefix}-*.js"))
    assert found, f"no {prefix} chunk in {ASSETS}"
    return found[0]


def test_index_html_loads_only_local_files():
    html = _read(STATIC / "index.html")
    refs = re.findall(r'(?:src|href)="([^"]+)"', html)
    assert refs, "index.html references nothing?"
    for ref in refs:
        assert not re.match(r"^(?:[a-z]+:)?//", ref, re.I), f"remote reference in index.html: {ref}"
        assert (STATIC / ref.removeprefix("./").lstrip("/")).is_file(), f"missing local file: {ref}"


def test_css_urls_and_fonts_are_bundled():
    fonts = 0
    for css in ASSETS.glob("*.css"):
        text = _read(css)
        assert "@import url(http" not in text and "@import \"http" not in text, f"{css.name} imports remote CSS"
        for raw in re.findall(r"url\(([^)]+)\)", text):
            ref = raw.strip("'\" ")
            if ref.startswith(("data:", "#")):
                continue
            assert not re.match(r"^(?:[a-z]+:)?//", ref, re.I), f"{css.name}: remote url({ref})"
            assert (ASSETS / ref.removeprefix("./")).is_file(), f"{css.name}: missing {ref}"
            fonts += ref.endswith(".woff2")
    assert fonts > 0, "expected the Inter/JetBrains Mono fonts to be bundled as local woff2 files"


def test_no_font_or_cdn_hosts_anywhere():
    for p in STATIC.rglob("*"):
        if p.suffix in {".js", ".mjs", ".css", ".html"}:
            text = _read(p)
            for host in FONT_AND_CDN_HOSTS:
                assert host not in text, f"{p.name} references {host}"


def test_maplibre_and_remote_styles_load_only_on_demand():
    """The default (offline) views never download MapLibre; it is a dynamic import for opt-in remote styles."""
    entries = [p.name for p in ASSETS.glob("index-*.js")] + [_chunk("ComparePage"), _chunk("IsochronesPage")]
    eager = _eager_chunks(entries)
    for name in eager:
        assert "maplibre" not in _read(ASSETS / name).lower(), f"{name} is loaded eagerly but contains MapLibre"
    vector = _chunk("vectorBasemap")
    assert vector not in eager
    assert f"./{vector}" in _read(ASSETS / _chunk("ComparePage")), "compare page should import the vector basemap lazily"


def test_remote_hosts_are_opt_in_choices_only():
    """Remote tile hosts appear only as labelled options, behind an explicit default of 'offline'."""
    compare = _read(ASSETS / _chunk("ComparePage"))
    assert "Offline grid" in compare and "(online)" in compare
    for host in REMOTE_MAP_HOSTS:
        for p in ASSETS.glob("*.js"):
            if host in _read(p):
                assert p.name.startswith(("ComparePage-", "IsochronesPage-")), f"{p.name} references {host}"


def _node_major() -> int:
    node = shutil.which("node")
    if not node:
        return 0
    try:
        out = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return 0
    m = re.match(r"v(\d+)", out.strip())
    return int(m.group(1)) if m else 0


@pytest.mark.skipif(not SCRIPT.is_file(), reason="web/scripts/check-offline.mjs not present")
def test_browser_makes_no_remote_requests():
    if _node_major() < 22:
        pytest.skip("needs Node 22+ for the browser check")
    proc = subprocess.run(["node", str(SCRIPT)], capture_output=True, text=True, timeout=180, cwd=ROOT / "web", env=os.environ.copy())
    if proc.returncode == 2 and "SKIP" in proc.stderr:
        pytest.skip(proc.stderr.strip())
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "control-remote-basemap" in proc.stdout  # the negative control ran
