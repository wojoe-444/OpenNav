"""Extract Overture Maps transportation data (OpenStreetMap-derived, ODbL) for a bbox.

Overture publishes the OSM road network as GeoParquet on a public S3 bucket.
We read Parquet footers over HTTPS, keep only row groups whose bbox statistics
intersect the area we need, and save the road segments to a local cache
(not committed). See `opennav data fetch`.
"""
from __future__ import annotations

import os
import shutil
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from .s3http import HTTPRangeFile, list_objects, list_prefixes

BUCKET = "https://overturemaps-us-west-2.s3.us-west-2.amazonaws.com"

SEGMENT_COLUMNS = [
    "id", "names", "subtype", "class", "subclass", "subclass_rules", "connectors",
    "road_surface", "road_flags", "level_rules", "access_restrictions", "speed_limits",
    "prohibited_transitions", "routes", "destinations", "geometry", "bbox",
]


def latest_release() -> str:
    rels = [p.rstrip("/").split("/")[-1] for p in list_prefixes(BUCKET, "release/")]
    return sorted(rels)[-1]


def _rg_stats(md, rg: int) -> dict[str, tuple[float, float]]:
    out = {}
    g = md.row_group(rg)
    for i in range(g.num_columns):
        c = g.column(i)
        if c.path_in_schema.startswith("bbox.") and c.statistics is not None and c.statistics.has_min_max:
            out[c.path_in_schema[5:]] = (c.statistics.min, c.statistics.max)
    return out


def _intersects(st, bbox) -> bool:
    w, s, e, n = bbox
    if not st:
        return True
    return not (st["xmin"][0] > e or st["xmax"][1] < w or st["ymin"][0] > n or st["ymax"][1] < s)


def _filter(t: pa.Table, bbox) -> pa.Table:
    w, s, e, n = bbox
    b = t.column("bbox")
    mask = pc.and_(
        pc.and_(pc.less_equal(pc.struct_field(b, "xmin"), e), pc.greater_equal(pc.struct_field(b, "xmax"), w)),
        pc.and_(pc.less_equal(pc.struct_field(b, "ymin"), n), pc.greater_equal(pc.struct_field(b, "ymax"), s)),
    )
    t = t.filter(mask)
    if "subtype" in t.column_names:
        t = t.filter(pc.equal(t.column("subtype"), "road"))
    return t


def _scan_file(key: str, size: int, bbox, columns, part: Path):
    """Write the rows of one Overture file that fall in bbox to `part`, one row group at a time.

    Returns (rows written, bytes downloaded). Only one row group is in memory at once, so a large area
    costs disk, not RAM. No part file is left when nothing matches."""
    f = HTTPRangeFile(f"{BUCKET}/{key}", size)
    pf = pq.ParquetFile(f)
    md = pf.metadata
    keep = [i for i in range(md.num_row_groups) if _intersects(_rg_stats(md, i), bbox)]
    writer, rows = None, 0
    try:
        for rg in keep:
            t = _filter(pf.read_row_group(rg, columns=columns), bbox)
            f.drop_cache()  # one row group's blocks at a time, not the whole file's
            if not t.num_rows:
                continue
            if writer is None:
                writer = pq.ParquetWriter(part, t.schema, compression="zstd")
            writer.write_table(t)
            rows += t.num_rows
    finally:
        if writer is not None:
            writer.close()
    return rows, f.bytes_fetched


ROW_GROUP_ROWS = 1 << 17   # rows per row group in the saved file


ADDRESS_COLUMNS = ["id", "number", "street", "unit", "postcode", "postal_city", "address_levels", "country",
                   "geometry", "bbox"]


def fetch_segments(bbox: tuple[float, float, float, float], out: Path, release: str | None = None,
                   log=print) -> Path:
    """Download road segments intersecting bbox=(west, south, east, north) to a Parquet file."""
    return fetch("transportation", "segment", SEGMENT_COLUMNS, bbox, out, release, log)


def fetch_addresses(bbox: tuple[float, float, float, float], out: Path, release: str | None = None,
                    log=print) -> Path:
    """Download address points (for geocoding) intersecting bbox to a Parquet file."""
    return fetch("addresses", "address", ADDRESS_COLUMNS, bbox, out, release, log)


def fetch(theme: str, type_: str, columns: list[str], bbox, out: Path, release: str | None = None,
          log=print, workers: int = 16) -> Path:
    """Stream the rows of one Overture theme/type in bbox into `out` (zstd Parquet).

    Each source file is filtered into its own temporary part next to `out`, one row group at a time; the
    parts are then copied, in source-file order, into one file that is renamed into place. Memory stays
    bounded by `workers` row groups, whatever the area, and an interrupted run leaves no `out` behind."""
    release = release or latest_release()
    objs = list_objects(BUCKET, f"release/{release}/theme={theme}/type={type_}/")
    log(f"Overture {release}: scanning {len(objs)} {type_} files for bbox {bbox}")
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=f".{out.name}.", dir=out.parent))
    try:
        parts = [tmp / f"part-{i:05d}.parquet" for i in range(len(objs))]
        fetched = 0
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for _rows, nbytes in ex.map(lambda a: _scan_file(a[0][0], a[0][1], bbox, columns, a[1]),
                                        zip(objs, parts)):
                fetched += nbytes
        parts = [p for p in parts if p.exists()]
        if not parts:
            raise ValueError(f"Overture {release} has no {type_} rows in bbox {bbox}")
        schema = pa.unify_schemas([pq.read_schema(p) for p in parts], promote_options="permissive")
        schema = schema.with_metadata({**(schema.metadata or {}),
                                       b"opennav_release": release.encode(),
                                       b"opennav_bbox": ",".join(map(str, bbox)).encode()})
        staged, rows, buf = tmp / "out.parquet", 0, []
        with pq.ParquetWriter(staged, schema, compression="zstd") as w:
            def flush():
                if buf:
                    w.write_table(pa.concat_tables(buf))
                    buf.clear()
            for p in parts:
                with pq.ParquetFile(p) as pf:
                    for i in range(pf.metadata.num_row_groups):
                        t = pf.read_row_group(i).cast(schema)
                        buf.append(t)
                        rows += t.num_rows
                        if sum(b.num_rows for b in buf) >= ROW_GROUP_ROWS:
                            flush()
                p.unlink()
            flush()
        os.replace(staged, out)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    log(f"saved {rows} {type_} rows to {out} ({fetched / 1e6:.0f} MB downloaded)")
    return out
