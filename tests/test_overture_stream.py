"""`opennav.data.overture.fetch` streams a large bbox to disk instead of holding it in memory.

No network: the bucket listing and the HTTP range reader are replaced by local Parquet files."""
from __future__ import annotations

import io

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from opennav.data import overture


class _LocalRange(io.FileIO):
    """Stands in for HTTPRangeFile: same constructor shape, reads a local file."""

    files: dict[str, str] = {}

    def __init__(self, url: str, size: int):
        super().__init__(self.files[url.rsplit("/", 1)[-1]], "rb")
        self.bytes_fetched = 0

    def read(self, n=-1):
        data = super().read(n)
        self.bytes_fetched += len(data)
        return data

    def drop_cache(self):
        pass


def _source(path, seed: int, n: int, rg: int):
    rng = np.random.default_rng(seed)
    x0 = rng.uniform(-10, 10, n)
    y0 = rng.uniform(-10, 10, n)
    t = pa.table({
        "id": [f"s{seed}-{i:05d}" for i in range(n)],
        "subtype": rng.choice(["road", "rail", "water"], n, p=[0.8, 0.1, 0.1]).tolist(),
        "class": rng.choice(["residential", "footway"], n).tolist(),
        "bbox": pa.StructArray.from_arrays(
            [pa.array(x0, pa.float32()), pa.array(x0 + 0.01, pa.float32()),
             pa.array(y0, pa.float32()), pa.array(y0 + 0.01, pa.float32())],
            names=["xmin", "xmax", "ymin", "ymax"]),
    })
    # Overture-like: row groups ordered by x so their bbox statistics prune.
    t = t.take(pa.array(np.argsort(x0)))
    pq.write_table(t, path, row_group_size=rg, write_statistics=True)
    return t


def _expected(t: pa.Table, bbox):
    w, s, e, n = bbox
    b = t.column("bbox")
    keep = [(b[i]["xmin"].as_py() <= e and b[i]["xmax"].as_py() >= w and b[i]["ymin"].as_py() <= n
             and b[i]["ymax"].as_py() >= s and t.column("subtype")[i].as_py() == "road") for i in range(t.num_rows)]
    return t.filter(pa.array(keep))


@pytest.fixture
def bucket(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    tables, objs = [], []
    for k in range(3):
        p = src / f"part-{k}.parquet"
        tables.append(_source(p, k, 4000, 250))
        objs.append((f"release/R/theme=transportation/type=segment/part-{k}.parquet", p.stat().st_size))
    _LocalRange.files = {o[0].rsplit("/", 1)[-1]: str(src / o[0].rsplit("/", 1)[-1]) for o in objs}
    monkeypatch.setattr(overture, "list_objects", lambda bucket, prefix: objs)
    monkeypatch.setattr(overture, "HTTPRangeFile", _LocalRange)
    monkeypatch.setattr(overture, "ROW_GROUP_ROWS", 700)
    return tables


def test_fetch_streams_same_rows_in_source_order(tmp_path, bucket):
    bbox = (-3.0, -4.0, 2.5, 5.0)
    out = tmp_path / "out" / "segments.parquet"
    overture.fetch("transportation", "segment", ["id", "subtype", "class", "bbox"], bbox, out, release="R",
                   log=lambda *_: None, workers=2)
    got = pq.read_table(out)
    want = pa.concat_tables([_expected(t, bbox) for t in bucket])
    assert got.num_rows == want.num_rows > 1000
    assert got.column("id").to_pylist() == want.column("id").to_pylist()  # source-file order, then row order
    assert set(got.column("subtype").to_pylist()) == {"road"}
    md = pq.ParquetFile(out).metadata
    assert md.metadata[b"opennav_release"] == b"R"
    assert md.metadata[b"opennav_bbox"] == b"-3.0,-4.0,2.5,5.0"
    assert md.num_row_groups > 1 and max(md.row_group(i).num_rows for i in range(md.num_row_groups)) < 1400
    assert sorted(x.name for x in out.parent.iterdir()) == ["segments.parquet"]  # no temporary parts left


def test_fetch_empty_bbox_leaves_nothing(tmp_path, bucket):
    out = tmp_path / "out" / "segments.parquet"
    with pytest.raises(ValueError, match="no segment rows"):
        overture.fetch("transportation", "segment", ["id", "subtype", "bbox"], (50.0, 50.0, 51.0, 51.0), out,
                       release="R", log=lambda *_: None, workers=2)
    assert list(out.parent.iterdir()) == []
