"""Custom regions: build a verified `.opennav` pack for any bounds, move it, import it offline (issue #77).

docs/custom-regions.md has the walkthrough. In short:

    from opennav.tiles.region import Bounds, build_region, import_pack, open_region

    b = Bounds.parse("-30.05,-20.04,-29.95,-19.96")              # west,south,east,north
    build_region(["roads.parquet"], "demo.opennav", bounds=b, name="demo",
                 attribution="Roads (c) Example Survey", license="CC-BY-4.0")
    import_pack("demo.opennav", "library/")                      # verify + copy, offline
    with open_region("library/", "demo") as store:               # a PackedTileStore
        TileRouter(store).route(o, d, when)

What this adds on top of #70 packs (`opennav/tiles/pack.py`, unchanged):

- **Bounds.** Any (west, south, east, north) box, checked and size-capped. Sources are clipped to it with the
  same rule the Overture extractor uses: a segment is kept when its bounding box touches the bounds.
- **Reproducible builds from local files.** The tile `data_version` is derived from a recipe (the bounds,
  the SHA-256 of every source, the build options and the cost parameters), never from a clock, a path or the
  order the sources were given. Rebuilding from the same bytes gives the same pack bytes on the same
  Python/OS (the #57 manifest records `build_host`); `content_digest` ignores that one field so builds on
  different hosts can be compared.
- **Explicit Overture acquisition.** `acquire_overture` is the only function here that can reach the
  network, it refuses unless `allow_network=True`, and it needs a release name. It writes a provenance
  sidecar beside the parquet so the build can carry the release, licence and attribution.
- **`region.json` inside the pack.** Name, bounds, coverage, sources (hashes, kinds, releases, licences),
  attribution and the recipe, bound to the tile manifest by `manifest_hash` and sealed by its own
  `region_hash`. Attribution is mandatory: a build fails rather than ship roads without credit.
- **Catalogs and mirrors.** `make_catalog` lists packs with size and SHA-256 and a list of mirrors (local
  directories, `file://` URLs, or http(s) base URLs). `fetch_from_catalog` tries each mirror in order and
  keeps the first copy whose size and SHA-256 match; http(s) mirrors need `allow_network=True`.
- **Offline import.** `import_pack` checks an expected SHA-256 (if given), deep-validates the pack, checks
  `region.json`, copies it into a library directory atomically and records it in `index.json`.

Integrity is SHA-256 throughout. It detects corruption and mix-ups; it is not a signature (see
docs/tile-packs.md). Nothing here uses pickle, and nothing but the two explicitly enabled paths above opens a
connection.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import shutil
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from .format import SCHEMA_VERSION
from .keys import TileError
from .pack import (CHUNK, MAX_MANIFEST_BYTES, PackError, PackIntegrityError, PackedTileStore, _read_member,
                   open_pack, pack, read_header, validate)

REGION_FILE = "region.json"
REGION_FORMAT = "opennav-region"
REGION_VERSION = 1
CATALOG_FORMAT = "opennav-region-catalog"
CATALOG_VERSION = 1
SOURCE_FORMAT = "opennav-source"
SOURCE_SUFFIX = ".source.json"
INDEX_FILE = "index.json"
BUILDER = "opennav.tiles.region@1"

OVERTURE_ATTRIBUTION = "© OpenStreetMap contributors, Overture Maps Foundation"
OVERTURE_LICENSE = "ODbL-1.0"

MAX_AREA_DEG2 = 4.0          # about 220 x 220 km at mid latitudes; pass max_area_deg2 to go bigger
COVERAGE_GRID = 16           # coverage is reported on a COVERAGE_GRID x COVERAGE_GRID grid over the bounds
MAX_REGION_BYTES = 1 << 20   # region.json and catalog size limits
MAX_CATALOG_BYTES = 8 << 20
_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_RELEASE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}(\.[0-9]+)?$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")

LIMITATIONS = [
    "bounds are a lon/lat box that may not cross the antimeridian; no polygons",
    "segments are kept when their bounding box touches the bounds, so roads may extend past them; "
    "connectors to segments outside are dropped and those roads end there",
    "car profile only, as in the #57 tile package",
    "SHA-256 integrity, not signatures: trust packs only from people you trust",
]


class RegionError(PackError):
    """A custom-region build, catalog or import problem (bad bounds, missing attribution, no network...)."""


def _canon(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _sha(obj) -> str:
    return hashlib.sha256(_canon(obj)).hexdigest()


def sha256_file(path: Path) -> tuple[int, str]:
    """(size, SHA-256 hex) of a file, read in CHUNK-sized pieces."""
    h, n = hashlib.sha256(), 0
    with open(path, "rb") as f:
        while True:
            b = f.read(CHUNK)
            if not b:
                break
            h.update(b)
            n += len(b)
    return n, h.hexdigest()


def _write_json_atomic(path: Path, obj) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        with open(tmp, "x", encoding="utf-8") as f:
            f.write(json.dumps(obj, indent=1, sort_keys=True, ensure_ascii=False) + "\n")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _read_json(path: Path, limit: int, what: str) -> dict:
    path = Path(path)
    if path.stat().st_size > limit:
        raise RegionError(f"{path}: {what} is larger than {limit} bytes")
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise RegionError(f"{path}: {what} is not valid JSON: {e}") from None
    if not isinstance(obj, dict):
        raise RegionError(f"{path}: {what} is not a JSON object")
    return obj


def check_name(name: str) -> str:
    if not isinstance(name, str) or not _NAME.match(name):
        raise RegionError(f"region name {name!r}: use 1-63 lowercase letters, digits and '-', starting with a "
                          "letter or digit")
    return name


# ----------------------------------------------------------------------------- bounds
@dataclass(frozen=True)
class Bounds:
    """A lon/lat box, (west, south, east, north) in degrees, WGS84. Does not cross the antimeridian."""
    west: float
    south: float
    east: float
    north: float

    def __post_init__(self):
        vals = (self.west, self.south, self.east, self.north)
        if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in vals):
            raise RegionError(f"bounds {vals}: every value must be a finite number")
        if not (-180.0 <= self.west < self.east <= 180.0):
            raise RegionError(f"bounds {vals}: need -180 <= west < east <= 180 (a box crossing the antimeridian "
                              "is not supported; split it in two regions)")
        if not (-90.0 <= self.south < self.north <= 90.0):
            raise RegionError(f"bounds {vals}: need -90 <= south < north <= 90")

    @classmethod
    def parse(cls, text: str) -> "Bounds":
        parts = [p.strip() for p in str(text).split(",")]
        if len(parts) != 4:
            raise RegionError(f"bounds {text!r}: expected 'west,south,east,north'")
        try:
            return cls(*(float(p) for p in parts))
        except ValueError:
            raise RegionError(f"bounds {text!r}: not four numbers") from None

    @classmethod
    def of(cls, value) -> "Bounds":
        if isinstance(value, Bounds):
            return value
        if isinstance(value, str):
            return cls.parse(value)
        try:
            w, s, e, n = (float(v) for v in value)
        except (TypeError, ValueError):
            raise RegionError(f"bounds {value!r}: expected (west, south, east, north)") from None
        return cls(w, s, e, n)

    def as_list(self) -> list[float]:
        return [float(self.west), float(self.south), float(self.east), float(self.north)]

    @property
    def area_deg2(self) -> float:
        return (self.east - self.west) * (self.north - self.south)

    def contains(self, lat: float, lon: float) -> bool:
        return self.west <= lon <= self.east and self.south <= lat <= self.north

    def check_area(self, max_area_deg2: float = MAX_AREA_DEG2) -> "Bounds":
        if self.area_deg2 > max_area_deg2:
            raise RegionError(f"bounds cover {self.area_deg2:.2f} square degrees, over the {max_area_deg2} limit "
                              "(pass max_area_deg2 / --max-area to build a bigger region deliberately)")
        return self


# ----------------------------------------------------------------------------- sources
def source_sidecar(path: Path) -> Path:
    path = Path(path)
    return path.with_name(path.name + SOURCE_SUFFIX)


def describe_source(path: Path, *, attribution: str | None = None, license: str | None = None) -> dict:
    """What a build records about one local segments parquet: size, SHA-256, rows, and where it came from.

    Provenance comes from, in order: a `<file>.source.json` sidecar (written by `acquire_overture`; ignored
    with an error if its SHA-256 does not match the file), parquet metadata from `opennav data fetch`
    (`opennav_release`), else it is a local file whose attribution and licence the caller must supply."""
    path = Path(path)
    if not path.is_file():
        raise RegionError(f"{path}: source file not found")
    size, sha = sha256_file(path)
    try:
        pf = pq.ParquetFile(path)
    except (pa.ArrowInvalid, OSError) as e:
        raise RegionError(f"{path}: not a readable parquet file: {e}") from None
    rows = pf.metadata.num_rows
    meta = pf.schema_arrow.metadata or {}
    desc = {"sha256": sha, "bytes": size, "rows": rows, "kind": "local", "release": None,
            "license": license, "attribution": attribution}
    side = source_sidecar(path)
    if side.exists():
        s = _read_json(side, MAX_REGION_BYTES, "source sidecar")
        if s.get("format") != SOURCE_FORMAT:
            raise RegionError(f"{side}: not an {SOURCE_FORMAT} sidecar")
        if s.get("sha256") != sha:
            raise RegionError(f"{side}: records SHA-256 {s.get('sha256')}, but {path.name} is {sha} "
                              "(the parquet changed after acquisition; re-acquire or delete the sidecar)")
        desc.update(kind=s.get("kind", "local"), release=s.get("release"))
        desc["license"] = s.get("license") or license
        desc["attribution"] = s.get("attribution") or attribution
    elif b"opennav_release" in meta:
        desc.update(kind="overture", release=meta[b"opennav_release"].decode("utf-8", "replace"))
    if desc["kind"] == "overture":  # Overture's own terms win over a caller default meant for local files
        desc["license"] = OVERTURE_LICENSE if desc["license"] in (None, license) else desc["license"]
        desc["attribution"] = OVERTURE_ATTRIBUTION if desc["attribution"] in (None, attribution) \
            else desc["attribution"]
    return desc


def _row_bboxes(batch: pa.RecordBatch) -> tuple[np.ndarray, np.ndarray]:
    """(xmin, ymin, xmax, ymax) per row and a validity mask, from the `bbox` column if present, else the WKB."""
    n = batch.num_rows
    names = batch.schema.names
    if "bbox" in names:
        b = batch.column(names.index("bbox"))
        cols = []
        for k in ("xmin", "ymin", "xmax", "ymax"):
            c = pc.struct_field(b, k)
            cols.append(np.asarray(pc.fill_null(c.cast(pa.float64()), float("nan"))))
        box = np.stack(cols, axis=1)
    else:
        from ..engine.graph import _wkb_linestring
        box = np.full((n, 4), np.nan)
        geoms = batch.column(names.index("geometry")).to_pylist()
        for i, g in enumerate(geoms):
            if not g:
                continue
            try:
                xy = _wkb_linestring(g)
            except (ValueError, IndexError):
                continue
            if len(xy):
                box[i] = (xy[:, 0].min(), xy[:, 1].min(), xy[:, 0].max(), xy[:, 1].max())
    return box, np.isfinite(box).all(axis=1)


def clip_sources(sources: list[Path], bounds: Bounds, out: Path) -> dict:
    """Merge local segments parquets, keep road segments whose bbox touches `bounds`, write `out`.

    Rows are de-duplicated by `id` (an identical row in two overlapping extracts is kept once; two different
    rows with one id are an error) and sorted by `id`, so neither file order nor row order changes the result.
    Reads in record batches; only kept rows are held in memory. Returns counts and the data extent."""
    bounds = Bounds.of(bounds)
    kept, stats = [], {"rows_read": 0, "rows_outside": 0, "rows_not_road": 0, "rows_no_geometry": 0}
    for src in sources:
        pf = pq.ParquetFile(src)
        for batch in pf.iter_batches(batch_size=65536):
            stats["rows_read"] += batch.num_rows
            for need in ("id", "geometry", "connectors"):
                if need not in batch.schema.names:
                    raise RegionError(f"{src}: no {need!r} column; expected Overture-shaped road segments")
            box, ok = _row_bboxes(batch)
            stats["rows_no_geometry"] += int((~ok).sum())
            inside = ok & (box[:, 0] <= bounds.east) & (box[:, 2] >= bounds.west) & \
                (box[:, 1] <= bounds.north) & (box[:, 3] >= bounds.south)
            stats["rows_outside"] += int((ok & ~inside).sum())
            mask = inside
            if "subtype" in batch.schema.names:
                st = batch.column(batch.schema.names.index("subtype"))
                road = np.asarray(pc.fill_null(pc.equal(st, "road"), True))  # a null subtype counts as road
                stats["rows_not_road"] += int((mask & ~road).sum())
                mask = mask & road
            if mask.any():
                t = pa.Table.from_batches([batch]).filter(pa.array(mask))
                kept.append((t, box[mask]))
    if not kept:
        raise RegionError(f"no road segments in {sources} touch bounds {bounds.as_list()}")
    table = pa.concat_tables([t for t, _ in kept], promote_options="permissive")
    boxes = np.concatenate([b for _, b in kept])
    ids = table.column("id").to_pylist()
    if any(i is None for i in ids):
        raise RegionError("a kept segment has no id")
    order = sorted(range(len(ids)), key=lambda i: ids[i])
    keep, dupes = [], 0
    for k, i in enumerate(order):
        if k and ids[i] == ids[order[k - 1]]:
            a, b = table.slice(order[k - 1], 1).to_pylist()[0], table.slice(i, 1).to_pylist()[0]
            if a != b:
                raise RegionError(f"segment {ids[i]!r} appears twice with different contents; the sources disagree")
            dupes += 1
            continue
        keep.append(i)
    idx = pa.array(keep, type=pa.int64())
    table = table.take(idx).replace_schema_metadata(None)
    boxes = boxes[np.asarray(keep)]
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(table, out, compression="zstd")
    ext = [float(boxes[:, 0].min()), float(boxes[:, 1].min()), float(boxes[:, 2].max()), float(boxes[:, 3].max())]
    return {**stats, "rows_duplicate": dupes, "rows_kept": len(keep), "segments_extent": ext}


# ----------------------------------------------------------------------------- Overture (explicit network)
def acquire_overture(bounds, out: Path, *, release: str, allow_network: bool = False,
                     max_area_deg2: float = MAX_AREA_DEG2, log=print) -> dict:
    """Download Overture road segments for `bounds` into `out` and write `<out>.source.json` beside it.

    This is the only network path of this module and it is off unless `allow_network=True`. `release` must be
    a pinned Overture release name (e.g. "2026-11-19.0"), or the literal "latest", which is resolved once and
    recorded, so a build always names the exact data it used. Requests go to Overture's public bucket through
    `opennav.data.overture`; no key, account or paid service is involved."""
    bounds = Bounds.of(bounds).check_area(max_area_deg2)
    if not allow_network:
        raise RegionError("acquiring Overture data downloads it from the internet; pass allow_network=True "
                          "(--allow-network) to do that on purpose, or build from local files instead")
    if release != "latest" and not (isinstance(release, str) and _RELEASE.match(release)):
        raise RegionError(f"release {release!r}: give a pinned Overture release like '2026-11-19.0' or 'latest'")
    from ..data import overture
    if release == "latest":
        release = overture.latest_release()
        log(f"latest Overture release is {release}")
    out = Path(out)
    overture.fetch_segments((bounds.west, bounds.south, bounds.east, bounds.north), out, release=release, log=log)
    size, sha = sha256_file(out)
    side = {"format": SOURCE_FORMAT, "kind": "overture", "release": release, "theme": "transportation",
            "type": "segment", "bounds": bounds.as_list(), "sha256": sha, "bytes": size,
            "rows": pq.ParquetFile(out).metadata.num_rows, "license": OVERTURE_LICENSE,
            "attribution": OVERTURE_ATTRIBUTION}
    _write_json_atomic(source_sidecar(out), side)
    return side


# ----------------------------------------------------------------------------- build
def _coverage(g, bounds: Bounds, clip: dict, manifest: dict) -> dict:
    lat, lon = np.asarray(g.node_lat), np.asarray(g.node_lon)
    inside = (lon >= bounds.west) & (lon <= bounds.east) & (lat >= bounds.south) & (lat <= bounds.north)
    k = COVERAGE_GRID
    cx = np.clip(((lon[inside] - bounds.west) / (bounds.east - bounds.west) * k).astype(int), 0, k - 1)
    cy = np.clip(((lat[inside] - bounds.south) / (bounds.north - bounds.south) * k).astype(int), 0, k - 1)
    cells = len(set(zip(cx.tolist(), cy.tolist())))
    t = manifest["totals"]
    return {
        "segments_read": clip["rows_read"], "segments_kept": clip["rows_kept"],
        "segments_outside": clip["rows_outside"], "segments_not_road": clip["rows_not_road"],
        "segments_duplicate": clip["rows_duplicate"], "segments_no_geometry": clip["rows_no_geometry"],
        "segments_extent": clip["segments_extent"],
        "node_extent": [float(lon.min()), float(lat.min()), float(lon.max()), float(lat.max())],
        "nodes": t["nodes"], "nodes_inside_bounds": int(inside.sum()), "edges": t["edges"], "tiles": t["tiles"],
        "grid": [k, k], "grid_cells_with_nodes": cells, "grid_fraction_with_nodes": round(cells / (k * k), 6),
    }


def build_region(sources, out: Path, *, bounds, name: str, attribution: str | None = None,
                 license: str | None = None, tile_target_edges: int = 15000, params=None,
                 max_area_deg2: float = MAX_AREA_DEG2, snap_order: bool = False, overwrite: bool = False,
                 work_dir: Path | None = None, log=print) -> dict:
    """Build `out` (a `.opennav` pack holding `region.json`) from local segments parquets, offline.

    `attribution`/`license` apply to sources that do not carry their own (Overture sources do). Every source
    must end up with an attribution, or the build stops. Returns the region summary plus the pack's path,
    size and SHA-256."""
    from ..engine.graph import build_graph
    from ..engine.profile import Params
    from .build import build_tiles
    from .vehicle import scan_vehicle_rules

    name = check_name(name)
    bounds = Bounds.of(bounds).check_area(max_area_deg2)
    sources = [Path(s) for s in ([sources] if isinstance(sources, (str, os.PathLike)) else sources)]
    if not sources:
        raise RegionError("no source files given")
    if not isinstance(tile_target_edges, int) or tile_target_edges < 1:
        raise RegionError("tile_target_edges must be a positive integer")
    out = Path(out)
    if out.exists() and not overwrite:
        raise RegionError(f"{out}: already exists (pass overwrite=True to replace it)")
    descs = [describe_source(s, attribution=attribution, license=license) for s in sources]
    missing = [str(s) for s, d in zip(sources, descs) if not (d["attribution"] or "").strip()]
    if missing:
        raise RegionError(f"no attribution for {missing}: pass attribution= (--attribution) naming who made the "
                          "road data, as its licence requires")
    by_sha: dict[str, dict] = {}
    for d in descs:
        by_sha.setdefault(d["sha256"], d)  # the same file given twice counts once
    pairs = sorted(by_sha.items())
    src_list = [d for _, d in pairs]
    src_paths = [next(s for s, d in zip(sources, descs) if d["sha256"] == sha) for sha, _ in pairs]
    params = params or Params.load()
    from ..engine.graph import GRAPH_BUILD
    recipe = {"builder": BUILDER, "schema_version": SCHEMA_VERSION, "graph_build": GRAPH_BUILD,
              "name": name, "bounds": bounds.as_list(),
              "sources": [d["sha256"] for d in src_list], "tile_target_edges": tile_target_edges,
              "snap_order": bool(snap_order), "params_sha256": _sha(asdict(params))}
    recipe_hash = _sha(recipe)
    data_version = f"{name}+{recipe_hash[:16]}"

    parent = Path(work_dir) if work_dir else out.parent
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".opennav-region-", dir=parent) as tmp:
        tmp = Path(tmp)
        seg = tmp / "segments.parquet"
        clip = clip_sources(src_paths, bounds, seg)
        log(f"{name}: kept {clip['rows_kept']} of {clip['rows_read']} segments inside {bounds.as_list()}")
        g = build_graph(seg, log=log)
        if g.n_edges == 0:
            raise RegionError(f"{name}: the kept segments contain no drivable road")
        pkg = tmp / "pkg"
        manifest = build_tiles(g, pkg, params=params, tile_target_edges=tile_target_edges,
                               data_version=data_version, vehicle=scan_vehicle_rules(seg), log=log)
        if snap_order:
            from .snap import write_snap_order
            write_snap_order(g, pkg)
        licenses = sorted({d["license"] for d in src_list if d["license"]})
        attributions = sorted({d["attribution"].strip() for d in src_list})
        body = {
            "format": REGION_FORMAT, "region_version": REGION_VERSION, "name": name,
            "bounds": bounds.as_list(), "coverage": _coverage(g, bounds, clip, manifest),
            "sources": [{k: d[k] for k in ("sha256", "bytes", "rows", "kind", "release", "license", "attribution")}
                        for d in src_list],
            "attribution": attributions, "licenses": licenses,
            "recipe": recipe, "recipe_hash": recipe_hash,
            "tiles": {"data_version": data_version, "manifest_hash": manifest["manifest_hash"],
                      "schema_version": manifest["schema_version"], "profile": manifest["profile"]},
            "limitations": LIMITATIONS,
        }
        body["region_hash"] = _sha(body)
        (pkg / REGION_FILE).write_text(json.dumps(body, indent=1, sort_keys=True, ensure_ascii=False) + "\n",
                                       encoding="utf-8")
        res = pack(pkg, out, overwrite=overwrite)
        digest = content_digest(manifest, body)
    size, sha = sha256_file(out)
    log(f"{name}: wrote {out} ({size} bytes, sha256 {sha[:12]}...)")
    return {"path": str(out), "bytes": size, "sha256": sha, "files": res["files"], "content_digest": digest,
            "region": body}


def content_digest(manifest: dict, region: dict) -> str:
    """A host-independent digest of a build: the tile manifest without `build_host` and its hash (both of
    which cover the host fields), plus `region.json`. The manifest lists every tile's SHA-256."""
    m = {k: v for k, v in manifest.items() if k not in ("build_host", "manifest_hash")}
    return _sha({"manifest": m, "region": region})


# ----------------------------------------------------------------------------- read region.json
def check_region(body: dict, manifest: dict, where: str) -> dict:
    """Validate a parsed `region.json` against the tile manifest it travels with."""
    if not isinstance(body, dict) or body.get("format") != REGION_FORMAT:
        raise PackIntegrityError(f"{where}: not an {REGION_FORMAT} document")
    if body.get("region_version") != REGION_VERSION:
        raise RegionError(f"{where}: region_version {body.get('region_version')!r}, reader is {REGION_VERSION}")
    if body.get("region_hash") != _sha({k: v for k, v in body.items() if k != "region_hash"}):
        raise PackIntegrityError(f"{where}: region_hash does not verify (region.json edited or corrupt)")
    t = body.get("tiles") or {}
    if t.get("manifest_hash") != manifest.get("manifest_hash") or t.get("data_version") != manifest.get("data_version"):
        raise PackIntegrityError(f"{where}: region.json belongs to a different tile package")
    check_name(body.get("name"))
    Bounds.of(body.get("bounds"))
    attr = body.get("attribution")
    if not isinstance(attr, list) or not attr or not all(isinstance(a, str) and a.strip() for a in attr):
        raise PackIntegrityError(f"{where}: region.json carries no attribution")
    if not isinstance(body.get("sources"), list) or not body["sources"]:
        raise PackIntegrityError(f"{where}: region.json lists no sources")
    return body


def read_region(path: Path) -> dict:
    """`region.json` of a pack (checked against the pack header and manifest) or of an unpacked package."""
    path = Path(path)
    if path.is_dir():
        from .store import TileStore
        st = TileStore(path)
        rp = path / REGION_FILE
        if not rp.exists():
            raise RegionError(f"{path}: no {REGION_FILE}; not a custom-region package")
        return check_region(_read_json(rp, MAX_REGION_BYTES, REGION_FILE), st.manifest, str(rp))
    hdr = read_header(path)
    e = hdr.by_path.get(REGION_FILE)
    if e is None:
        raise RegionError(f"{path}: no {REGION_FILE}; a plain #70 pack, not a custom region (rebuild it with "
                          "build_region, or use opennav.tiles.pack directly)")
    with open(path, "rb") as f:
        from .pack import _manifest_from_pack
        manifest = _manifest_from_pack(f, hdr, str(path))
        raw = _read_member(f, e, min(MAX_REGION_BYTES, MAX_MANIFEST_BYTES))
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as err:
        raise PackIntegrityError(f"{path}: {REGION_FILE} is not valid JSON: {err}") from None
    return check_region(body, manifest, f"{path}:{REGION_FILE}")


def inspect_region(path: Path, *, deep: bool = True) -> dict:
    """Validate a region pack (deep by default) and return its summary, region.json and file SHA-256."""
    v = validate(path, deep=deep)
    body = read_region(path)
    size, sha = sha256_file(path)
    return {"pack": v, "bytes": size, "sha256": sha, "region": body}


# ----------------------------------------------------------------------------- catalogs and mirrors
def make_catalog(packs, out: Path, *, mirrors=(".",)) -> dict:
    """Write a catalog listing each pack (deep-validated first) and the mirrors that hold them.

    A mirror is a base location where every listed `file` can be found: a directory (absolute, or relative
    to the catalog), a `file://` URL, or an http(s) URL. The catalog records each pack's size and SHA-256, so
    any mirror's copy can be checked offline; it is sealed by `catalog_hash` (integrity, not a signature)."""
    entries, names = [], set()
    for p in packs:
        info = inspect_region(Path(p))
        r = info["region"]
        if r["name"] in names:
            raise RegionError(f"two packs named {r['name']!r} in one catalog")
        names.add(r["name"])
        entries.append({"name": r["name"], "file": Path(p).name, "bytes": info["bytes"], "sha256": info["sha256"],
                        "data_version": r["tiles"]["data_version"], "manifest_hash": r["tiles"]["manifest_hash"],
                        "region_hash": r["region_hash"], "bounds": r["bounds"], "attribution": r["attribution"],
                        "licenses": r["licenses"]})
    for m in mirrors:
        if not isinstance(m, str) or not m:
            raise RegionError(f"mirror {m!r}: expected a directory or URL")
    body = {"format": CATALOG_FORMAT, "catalog_version": CATALOG_VERSION, "mirrors": list(mirrors),
            "regions": sorted(entries, key=lambda e: e["name"])}
    body["catalog_hash"] = _sha(body)
    _write_json_atomic(Path(out), body)
    return body


def read_catalog(path: Path) -> dict:
    body = _read_json(Path(path), MAX_CATALOG_BYTES, "catalog")
    if body.get("format") != CATALOG_FORMAT:
        raise RegionError(f"{path}: not an {CATALOG_FORMAT}")
    if body.get("catalog_version") != CATALOG_VERSION:
        raise RegionError(f"{path}: catalog_version {body.get('catalog_version')!r}, reader is {CATALOG_VERSION}")
    if body.get("catalog_hash") != _sha({k: v for k, v in body.items() if k != "catalog_hash"}):
        raise PackIntegrityError(f"{path}: catalog_hash does not verify (catalog edited or corrupt)")
    for e in body.get("regions", []):
        check_name(e.get("name"))
        if not _HEX64.match(str(e.get("sha256"))) or not isinstance(e.get("bytes"), int):
            raise PackIntegrityError(f"{path}: entry {e.get('name')!r} has no valid size/sha256")
        if Path(e.get("file", "")).name != e.get("file") or not str(e.get("file")).endswith(".opennav"):
            raise PackIntegrityError(f"{path}: entry {e.get('name')!r} has an unsafe file name {e.get('file')!r}")
    return body


def _mirror_location(mirror: str, file: str, catalog_dir: Path) -> tuple[str, str]:
    """('path', local path) or ('http', url)."""
    low = mirror.lower()
    if low.startswith(("http://", "https://")):
        return "http", mirror.rstrip("/") + "/" + file
    if low.startswith("file://"):
        from urllib.parse import urlparse
        from urllib.request import url2pathname
        u = urlparse(mirror)
        return "path", str(Path(url2pathname(u.netloc + u.path) if u.netloc else url2pathname(u.path)) / file)
    if "://" in mirror:
        raise RegionError(f"mirror {mirror!r}: only directories, file:// and http(s):// are supported")
    base = Path(mirror)
    return "path", str((base if base.is_absolute() else catalog_dir / base) / file)


def _copy_checked(read_chunk, dest: Path, size: int, sha: str) -> None:
    """Stream into `dest` (new file), refusing more than `size` bytes; check size and SHA-256 at the end."""
    h, n = hashlib.sha256(), 0
    with open(dest, "xb") as w:
        while True:
            b = read_chunk(CHUNK)
            if not b:
                break
            n += len(b)
            if n > size:
                raise PackIntegrityError(f"more than the catalog's {size} bytes")
            h.update(b)
            w.write(b)
    if n != size:
        raise PackIntegrityError(f"{n} bytes, catalog says {size}")
    if h.hexdigest() != sha:
        raise PackIntegrityError("SHA-256 does not match the catalog")


def fetch_from_catalog(catalog: Path, name: str, dest_dir: Path, *, allow_network: bool = False,
                       opener=None, log=print) -> Path:
    """Get pack `name` from the first mirror whose copy has the catalog's size and SHA-256.

    Local and `file://` mirrors are read offline. http(s) mirrors are skipped (and reported) unless
    `allow_network=True`; `opener(url)` (default `urllib.request.urlopen`) must return a readable response.
    A bad copy never reaches `dest_dir`: each attempt streams into a temporary file that is removed on
    failure. Returns the path of the verified pack in `dest_dir`."""
    catalog = Path(catalog)
    cat = read_catalog(catalog)
    entry = next((e for e in cat["regions"] if e["name"] == name), None)
    if entry is None:
        raise RegionError(f"{catalog}: no region named {name!r} (has {[e['name'] for e in cat['regions']]})")
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    final = dest_dir / entry["file"]
    if final.exists():
        if sha256_file(final) == (entry["bytes"], entry["sha256"]):
            return final
        raise RegionError(f"{final}: exists with different contents")
    errors = []
    for m in cat["mirrors"]:
        kind, loc = _mirror_location(m, entry["file"], catalog.parent)
        if kind == "http" and not allow_network:
            errors.append(f"{loc}: skipped (network mirror; pass allow_network=True / --allow-network)")
            continue
        tmp = dest_dir / f".{entry['file']}.{os.getpid()}.{secrets.token_hex(4)}.part"
        try:
            if kind == "path":
                with open(loc, "rb") as r:
                    _copy_checked(r.read, tmp, entry["bytes"], entry["sha256"])
            else:
                if opener is None:
                    from urllib.request import urlopen as opener
                with opener(loc) as r:
                    _copy_checked(r.read, tmp, entry["bytes"], entry["sha256"])
            os.replace(tmp, final)
            log(f"{name}: verified copy from {loc}")
            return final
        except (OSError, TileError, ValueError) as e:
            errors.append(f"{loc}: {e}")
            tmp.unlink(missing_ok=True)
    raise RegionError(f"no mirror had a good copy of {name!r}:\n  " + "\n  ".join(errors))


# ----------------------------------------------------------------------------- offline import / library
def _load_index(library: Path) -> dict:
    p = Path(library) / INDEX_FILE
    if not p.exists():
        return {"format": "opennav-region-library", "version": 1, "regions": {}}
    idx = _read_json(p, MAX_CATALOG_BYTES, "library index")
    if idx.get("format") != "opennav-region-library":
        raise RegionError(f"{p}: not an opennav region library index")
    return idx


@contextmanager
def _library_writer(library: Path):
    """Serialize pack publication and index updates. Closing releases the OS lock."""
    library.mkdir(parents=True, exist_ok=True)
    # Keep the lock file so waiting writers always lock the same inode.
    with (library / ".import.lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def import_pack(path: Path, library: Path, *, expected_sha256: str | None = None, log=print) -> dict:
    """Verify a region pack and add it to `library` (a directory), offline.

    Checks, before anything is written: the expected SHA-256 if given, a deep `validate` (header, manifest,
    every payload hash, every tile header) and `region.json` (sealed, bound to the manifest, attributed).
    The pack is then copied to `library/<name>/<data_version>.opennav` through a temporary file, re-hashed,
    and recorded in `library/index.json` as that name's current version. Importing the same pack again is a
    no-op. Returns the index entry."""
    path, library = Path(path), Path(library)
    size, sha = sha256_file(path)
    if expected_sha256 is not None and sha != expected_sha256.lower():
        raise PackIntegrityError(f"{path}: SHA-256 {sha} is not the expected {expected_sha256}")
    validate(path, deep=True)
    region = read_region(path)
    with _library_writer(library):
        entry = _publish_pack(path, library, size, sha, region)
    log(f"imported {entry['name']} ({entry['data_version']}) into {library}")
    return entry


def _publish_pack(path, library, size, sha, region):
    name, dv = region["name"], region["tiles"]["data_version"]
    fname = re.sub(r"[^A-Za-z0-9._-]", "_", dv) + ".opennav"
    target_dir = library / name
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / fname
    if target.exists():
        if sha256_file(target) != (size, sha):
            raise RegionError(f"{target}: exists with different contents for the same data_version")
    else:
        tmp = target_dir / f".{fname}.{os.getpid()}.{secrets.token_hex(4)}.part"
        try:
            with open(path, "rb") as r:
                _copy_checked(r.read, tmp, size, sha)
            os.replace(tmp, target)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    entry = {"name": name, "data_version": dv, "file": f"{name}/{fname}", "bytes": size, "sha256": sha,
             "bounds": region["bounds"], "attribution": region["attribution"], "licenses": region["licenses"],
             "manifest_hash": region["tiles"]["manifest_hash"], "region_hash": region["region_hash"]}
    idx = _load_index(library)
    idx["regions"][name] = entry
    _write_json_atomic(library / INDEX_FILE, idx)
    return entry


def list_regions(library: Path) -> list[dict]:
    return [e for _, e in sorted(_load_index(Path(library))["regions"].items())]


def verify_library(library: Path) -> list[dict]:
    """Re-check every imported pack: file SHA-256 against the index, deep validate, region.json."""
    library = Path(library)
    out = []
    for e in list_regions(library):
        p = library / e["file"]
        if not p.exists():
            raise PackIntegrityError(f"{p}: listed in the library index but missing")
        if sha256_file(p) != (e["bytes"], e["sha256"]):
            raise PackIntegrityError(f"{p}: does not match the SHA-256 recorded at import")
        validate(p, deep=True)
        if read_region(p)["region_hash"] != e["region_hash"]:
            raise PackIntegrityError(f"{p}: region.json differs from the one imported")
        out.append(e)
    return out


def open_region(library: Path, name: str, *, verify: str = "manifest") -> PackedTileStore:
    """Open an imported region for routing in place (`TileRouter(open_region(lib, name))`)."""
    library = Path(library)
    e = _load_index(library)["regions"].get(name)
    if e is None:
        raise RegionError(f"{library}: no region named {name!r}; import it first")
    store = open_pack(library / e["file"], verify=verify)
    if store.manifest["manifest_hash"] != e["manifest_hash"]:
        store.close()
        raise PackIntegrityError(f"{e['file']}: manifest differs from the one imported")
    return store


def region_for(library: Path, points) -> str:
    """Name of the smallest imported region whose bounds hold every (lat, lon) point."""
    hits = []
    for e in list_regions(library):
        b = Bounds.of(e["bounds"])
        if all(b.contains(lat, lon) for lat, lon in points):
            hits.append((b.area_deg2, e["name"]))
    if not hits:
        raise RegionError(f"no imported region covers {list(points)}")
    return min(hits)[1]


# ----------------------------------------------------------------------------- CLI
def main(argv=None) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="python -m opennav.tiles.region",
                                 description="Custom regions as verified .opennav packs. Offline unless a command "
                                 "is given --allow-network.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("acquire", help="download Overture road segments for bounds (needs --allow-network)")
    a.add_argument("--bounds", required=True, help="west,south,east,north; write --bounds=W,S,E,N when west is negative")
    a.add_argument("--release", required=True, help="pinned Overture release, e.g. 2026-11-19.0, or 'latest'")
    a.add_argument("--out", required=True)
    a.add_argument("--allow-network", action="store_true")
    a.add_argument("--max-area", type=float, default=MAX_AREA_DEG2)
    b = sub.add_parser("build", help="build a region pack from local segments parquet files (offline)")
    b.add_argument("--name", required=True)
    b.add_argument("--bounds", required=True, help="west,south,east,north; write --bounds=W,S,E,N when west is negative")
    b.add_argument("--source", action="append", required=True, help="segments parquet; repeat for several")
    b.add_argument("--out", required=True)
    b.add_argument("--attribution", help="credit for sources without their own (required for local files)")
    b.add_argument("--license", help="licence of sources without their own, e.g. ODbL-1.0")
    b.add_argument("--tile-edges", type=int, default=15000)
    b.add_argument("--max-area", type=float, default=MAX_AREA_DEG2)
    b.add_argument("--snap-order", action="store_true", help="include the snap-order sidecar")
    b.add_argument("--overwrite", action="store_true")
    i = sub.add_parser("inspect", help="validate a region pack and print region.json")
    i.add_argument("pack")
    i.add_argument("--quick", action="store_true")
    c = sub.add_parser("catalog", help="write a catalog of region packs with their mirrors")
    c.add_argument("packs", nargs="+")
    c.add_argument("--out", required=True)
    c.add_argument("--mirror", action="append", help="directory or URL holding the packs (default: '.')")
    im = sub.add_parser("import", help="verify a region pack (or fetch one from a catalog) into a library")
    im.add_argument("pack", nargs="?")
    im.add_argument("--library", required=True)
    im.add_argument("--sha256")
    im.add_argument("--catalog")
    im.add_argument("--name")
    im.add_argument("--allow-network", action="store_true", help="let http(s) mirrors be used")
    ls = sub.add_parser("list", help="list the regions in a library")
    ls.add_argument("--library", required=True)
    ls.add_argument("--verify", action="store_true", help="re-hash and deep-validate every pack")
    args = ap.parse_args(argv)
    try:
        if args.cmd == "acquire":
            s = acquire_overture(Bounds.parse(args.bounds), Path(args.out), release=args.release,
                                 allow_network=args.allow_network, max_area_deg2=args.max_area)
            print(f"acquired {s['rows']} segments, Overture {s['release']} -> {args.out}")
        elif args.cmd == "build":
            r = build_region(args.source, Path(args.out), bounds=Bounds.parse(args.bounds), name=args.name,
                             attribution=args.attribution, license=args.license, tile_target_edges=args.tile_edges,
                             max_area_deg2=args.max_area, snap_order=args.snap_order, overwrite=args.overwrite)
            print(json.dumps({k: r[k] for k in ("path", "bytes", "sha256", "content_digest")}, indent=1))
        elif args.cmd == "inspect":
            r = inspect_region(Path(args.pack), deep=not args.quick)
            print(json.dumps({"bytes": r["bytes"], "sha256": r["sha256"], "region": r["region"]}, indent=1,
                             sort_keys=True, ensure_ascii=False))
        elif args.cmd == "catalog":
            cat = make_catalog(args.packs, Path(args.out), mirrors=args.mirror or ["."])
            print(f"catalog of {len(cat['regions'])} region(s), {len(cat['mirrors'])} mirror(s) -> {args.out}")
        elif args.cmd == "import":
            if args.catalog:
                if not args.name or args.pack:
                    ap.error("import --catalog needs --name and no PACK")
                lib = Path(args.library)
                incoming = lib / ".incoming"
                got = fetch_from_catalog(Path(args.catalog), args.name, incoming, allow_network=args.allow_network)
                try:
                    e = import_pack(got, lib)
                finally:
                    shutil.rmtree(incoming, ignore_errors=True)
            elif args.pack:
                e = import_pack(Path(args.pack), Path(args.library), expected_sha256=args.sha256)
            else:
                ap.error("import needs PACK or --catalog with --name")
            print(f"ok: {e['name']} {e['data_version']} ({e['bytes']} bytes); attribution: "
                  f"{'; '.join(e['attribution'])}")
        else:
            rows = verify_library(Path(args.library)) if args.verify else list_regions(Path(args.library))
            for e in rows:
                print(f"{e['name']}\t{e['data_version']}\t{','.join(str(x) for x in e['bounds'])}\t"
                      f"{'; '.join(e['attribution'])}")
            if args.verify:
                print(f"ok: {len(rows)} region(s) verified")
    except (TileError, OSError) as e:
        print(f"FAILED: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
