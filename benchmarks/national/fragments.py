"""Check unreachable endpoints against the monolithic oracle on a local clip of the source parquet.

    python -m benchmarks.national.fragments SEGMENTS.parquet OUT.json --point NAME=LAT,LON ... [--radius 0.25]

One pass over the parquet clips every box (rows whose bbox meets LAT +- r, LON +- r), then for each point the
oracle (`build_graph` + `Router.snap`) snaps it and reports the strongly connected component (node graph, turn bans
ignored) of the snapped edge: its size in nodes against the clip's largest component. A snapped edge in a small
component is a fragment in the source data (island, private/parking network, one-way dead end), not a tile bug.
"""
from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path


def main(argv=None) -> int:
    import numpy as np
    import pyarrow.compute as pc
    import pyarrow.parquet as pq
    from scipy.sparse import csr_matrix
    from scipy.sparse.csgraph import connected_components

    from opennav.engine.graph import build_graph
    from opennav.engine.search import Router

    ap = argparse.ArgumentParser()
    ap.add_argument("parquet"); ap.add_argument("out")
    ap.add_argument("--point", action="append", required=True)
    ap.add_argument("--radius", type=float, default=0.25)
    a = ap.parse_args(argv)
    pts = []
    for p in a.point:
        name, ll = p.split("=")
        lat, lon = (float(x) for x in ll.split(","))
        pts.append((name, lat, lon))
    r = a.radius
    pf = pq.ParquetFile(a.parquet, pre_buffer=False)
    tmp = Path(tempfile.mkdtemp(prefix="frag-"))
    writers = {}
    for i in range(pf.metadata.num_row_groups):
        t = pf.read_row_group(i)
        bb = t.column("bbox")
        xmin, xmax = pc.struct_field(bb, "xmin"), pc.struct_field(bb, "xmax")
        ymin, ymax = pc.struct_field(bb, "ymin"), pc.struct_field(bb, "ymax")
        for name, lat, lon in pts:
            m = pc.and_(pc.and_(pc.less_equal(xmin, lon + r), pc.greater_equal(xmax, lon - r)),
                        pc.and_(pc.less_equal(ymin, lat + r), pc.greater_equal(ymax, lat - r)))
            s = t.filter(m)
            if s.num_rows:
                if name not in writers:
                    writers[name] = pq.ParquetWriter(tmp / f"{name}.parquet", s.schema)
                writers[name].write_table(s)
    for w in writers.values():
        w.close()
    out = []
    for name, lat, lon in pts:
        rec = {"name": name, "lat": lat, "lon": lon, "radius_deg": r}
        g = build_graph(tmp / f"{name}.parquet", log=lambda *x: None)
        n = g.n_nodes
        adj = csr_matrix((np.ones(g.n_edges, dtype=np.int8), (g.src, g.dst)), shape=(n, n))
        ncomp, lab = connected_components(adj, directed=True, connection="strong")
        sizes = np.bincount(lab)
        rec.update(clip_edges=int(g.n_edges), clip_nodes=int(n), largest_scc=int(sizes.max()))
        try:
            snap = Router(g).snap(lat, lon)
            e0, f0 = snap.edges[0]
            rec["snap_edges"] = []
            for e, f in snap.edges:
                rec["snap_edges"].append({"seg": g.seg_ids[g.seg_idx[e]], "cls": int(g.cls[e]), "flags": int(g.flags[e]),
                                          "length_m": round(float(g.length_m[e]), 1),
                                          "scc_size_src": int(sizes[lab[g.src[e]]]),
                                          "scc_size_dst": int(sizes[lab[g.dst[e]]]),
                                          "in_largest": bool(sizes[lab[g.dst[e]]] == sizes.max())})
        except Exception as e:                       # noqa: BLE001
            rec["snap_error"] = f"{type(e).__name__}: {str(e)[:200]}"
            # nearest node of the clip graph, for the record
            d = (g.node_lat - lat) ** 2 + ((g.node_lon - lon) * np.cos(np.radians(lat))) ** 2
            j = int(np.argmin(d)) if n else -1
            if j >= 0:
                rec["nearest_node_m"] = round(float(np.sqrt(d[j]) * 111_320), 1)
        out.append(rec)
        print(json.dumps(rec), flush=True)
    Path(a.out).write_text(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
