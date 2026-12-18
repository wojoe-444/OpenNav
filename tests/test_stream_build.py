"""Offline tests for the streaming tile builder (opennav/tiles/stream.py, docs/tile-usage.md "Streaming builder").

The in-memory builder (`build_tiles_from_parquet`) is the oracle: in the default (canonical) mode the streaming
package must be byte-identical to it (manifest and every tile), whatever the batch, bucket, chunk and tile-group
sizes, and both must be byte-identical under row shuffles (G2). The legacy `order="file"` must differ from the
oracle only through the two choices graph build 1 made in row order. The anchored (national@1) traffic mode must reproduce a metro's
stored traffic columns inside a larger package (design P8).
"""
from __future__ import annotations

import json
import random
import sys
from pathlib import Path

import numpy as np
import pytest

from opennav.engine import graph as G
from opennav.engine.graph import build_graph
from opennav.engine.profile import Params
from opennav.tiles import TileStore, build_tiles_from_parquet, check_build_parity, parity_ok
from opennav.tiles.__main__ import main as tiles_main
from opennav.tiles.format import decode_tile
from opennav.tiles.stream import _split_line, build_tiles_streaming

sys.path.insert(0, str(Path(__file__).parent))
from test_tiles import CUT, fixture_rows, grid_rows, seg, write_parquet  # noqa: E402

Q = lambda *a: None  # noqa: E731
# Small sizes force many batches, connector buckets, plan chunks, cell buckets and tile groups.
TINY = {"batch_rows": 7, "H": 5, "C": 3, "group_edges": 9, "chunk": 4}


def rich_rows(rng: random.Random, n: int = 70, lon0: float = -0.02, lat0: float = 33.0, prefix: str = "r",
              conn_prefix: str = "c"):
    """Random segments over a small lattice: several connectors per segment (some at interior vertices, some
    between vertices), loops, repeated connectors, links, parking, names/refs, speed limits, access rules with
    vehicle predicates, car-denied/heavy-allowed pieces, and single-hop bans with heading/final_heading."""
    step = 0.003
    lattice = [(lon0 + i * step, lat0 + j * step) for i in range(8) for j in range(6)]
    classes = ["motorway", "trunk", "primary", "secondary", "tertiary", "residential", "residential",
               "service", "unclassified", "living_street", "footway"]
    rows = []
    for k in range(n):
        m = rng.randint(2, 5)
        idx = rng.sample(range(len(lattice)), m)
        # the same connector gets slightly different coordinates from different segments (jitter), so which
        # segment "sees" it first matters: that is the oracle's row-order sensitivity
        pts = [(lattice[i][0] + rng.uniform(-1e-5, 1e-5), lattice[i][1] + rng.uniform(-1e-5, 1e-5)) for i in idx]
        inner = sorted({rng.choice([rng.random(), rng.randint(1, m - 1) / (m - 1)]) for _ in range(rng.randint(0, 2))}
                       - {0.0, 1.0})
        conns = ([(f"{conn_prefix}{idx[0]}", 0.0)] + [(f"{conn_prefix}{rng.choice(idx)}", a) for a in inner]
                 + [(f"{conn_prefix}{idx[-1]}", 1.0)])
        if rng.random() < 0.05:
            conns[-1] = (conns[0][0], 1.0)          # loop: same connector at both ends
        access = None
        roll = rng.random()
        if roll < 0.1:
            access = [{"access_type": "denied", "when": {"heading": rng.choice(["forward", "backward"])}}]
        elif roll < 0.16:
            access = [{"access_type": "allowed", "when": {"using": ["at_destination"]}}]
        elif roll < 0.22:
            access = [{"access_type": "denied", "when": {"mode": ["car"]}},
                      {"access_type": "allowed", "when": {"mode": ["hgv"]}}]
        elif roll < 0.3:
            access = [{"access_type": "denied", "when": {"vehicle": [{"dimension": "height", "comparison":
                                                                      "greater_than", "value": 3.5, "unit": "m"}]},
                       "between": [0.0, rng.choice([0.5, 1.0])]}]
        cls = rng.choice(classes)
        row = seg(f"{prefix}{k}", pts, conns, cls=cls, name=rng.choice([None, "Main", "Oak", f"N{k % 5}"]),
                  access=access, routes=[{"network": "US:US", "ref": "41"}] if rng.random() < 0.1 else None,
                  speed=[{"max_speed": {"value": rng.choice([25, 45]), "unit": "mph"}}] if rng.random() < 0.2 else None)
        row["subclass"] = rng.choice([None, None, None, "link", "driveway", "parking_aisle"])
        if rng.random() < 0.15:
            row["road_flags"] = [{"values": ["is_bridge"], "between": None}]
        rows.append(row)
    by_conn = {}
    for r in rows:
        for c in r["connectors"]:
            by_conn.setdefault(c["connector_id"], []).append(r["id"])
    for r in rng.sample(rows, n // 3):
        c = rng.choice(r["connectors"])["connector_id"]
        other = [x for x in by_conn[c] if x != r["id"]] or [r["id"]]
        ban = {"sequence": [{"connector_id": c, "segment_id": rng.choice(other)}]}
        if rng.random() < 0.4:
            ban["when"] = {"heading": rng.choice(["forward", "backward"])}
        if rng.random() < 0.3:
            ban["final_heading"] = rng.choice(["forward", "backward"])
        if rng.random() < 0.1:
            ban["when"] = {"during": "Mo-Fr 07:00-09:00"}
        if rng.random() < 0.1:
            ban["when"] = {"vehicle": [{"dimension": "weight", "comparison": "greater_than", "value": 7.5,
                                        "unit": "t"}]}
        r["prohibited_transitions"] = [ban]
    return rows


def same_package(a: Path, b: Path) -> bool:
    ma, mb = (a / "manifest.json").read_bytes(), (b / "manifest.json").read_bytes()
    if ma != mb:
        return False
    for t in json.loads(ma)["tiles"]:
        if (a / t["file"]).read_bytes() != (b / t["file"]).read_bytes():
            return False
    return True


def oracle_and_stream(tmp_path, rows, name, **kw):
    pqt = write_parquet(rows, tmp_path / f"{name}.parquet")
    a, b = tmp_path / f"{name}-old", tmp_path / f"{name}-new"
    build_tiles_from_parquet(pqt, a, params=Params(), data_version="t", log=Q, **kw)
    m = build_tiles_streaming(pqt, b, params=Params(), data_version="t", log=Q, workers=1, tuning=TINY, **kw)
    return pqt, a, b, m


# --------------------------------------------------------------------------------------------- oracle parity
@pytest.mark.parametrize("kw", [dict(boundaries=CUT), dict(tile_target_edges=3), dict(tile_target_edges=10)])
def test_fixture_is_byte_identical_to_the_in_memory_builder(tmp_path, kw):
    _, a, b, m = oracle_and_stream(tmp_path, fixture_rows(), "fx", **kw)
    assert same_package(a, b)
    assert m["build_stats"]["batches"] >= 2 and m["build_stats"]["groups"] >= 1


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_random_corpus_is_byte_identical_and_passes_build_parity(tmp_path, seed):
    rows = rich_rows(random.Random(seed))
    pqt, a, b, m = oracle_and_stream(tmp_path, rows, f"rich{seed}", tile_target_edges=12)
    assert m["totals"]["tiles"] >= 4 and m["totals"]["ghost_arcs"] > 0 and m["totals"]["bans"] > 0
    assert same_package(a, b)
    g = build_graph(pqt, log=Q)
    rep = check_build_parity(TileStore(b, verify="full"), g, Params())
    assert parity_ok(rep), rep


def test_grid_with_bans_is_byte_identical(tmp_path):
    rows, _ = grid_rows(random.Random(11))
    _, a, b, _ = oracle_and_stream(tmp_path, rows, "grid", tile_target_edges=25)
    assert same_package(a, b)


def test_result_does_not_depend_on_sizes_or_worker_count(tmp_path):
    rows = rich_rows(random.Random(5))
    pqt = write_parquet(rows, tmp_path / "s.parquet")
    outs = []
    for i, (workers, tuning) in enumerate([(1, None), (1, TINY), (2, {"batch_rows": 11, "H": 3, "C": 2,
                                                                       "group_edges": 20, "chunk": 7})]):
        out = tmp_path / f"p{i}"
        build_tiles_streaming(pqt, out, params=Params(), tile_target_edges=10, workers=workers, tuning=tuning, log=Q)
        outs.append(out)
    assert same_package(outs[0], outs[1]) and same_package(outs[0], outs[2])
    assert not (tmp_path / "p0.work").exists()          # the work directory is removed


def test_input_split_over_several_files_equals_one_file(tmp_path):
    rows = rich_rows(random.Random(6))
    one = write_parquet(rows, tmp_path / "one.parquet")
    d = tmp_path / "parts"
    d.mkdir()
    write_parquet(rows[:30], d / "a.parquet")
    write_parquet(rows[30:], d / "b.parquet")
    build_tiles_streaming(one, tmp_path / "p1", params=Params(), tile_target_edges=10, workers=1, log=Q)
    build_tiles_streaming(d, tmp_path / "p2", params=Params(), tile_target_edges=10, workers=1, log=Q)
    assert same_package(tmp_path / "p1", tmp_path / "p2")


def test_split_line_is_bit_identical_to_the_oracle():
    rng = np.random.default_rng(3)
    for _ in range(300):
        n = int(rng.integers(2, 9))
        coords = np.c_[rng.uniform(-84.5, -84.3, n), rng.uniform(33.6, 33.9, n)]
        if rng.random() < 0.2:
            coords[1] = coords[0]                          # a zero-length step
        seglen = G.haversine(coords[:-1, 1], coords[:-1, 0], coords[1:, 1], coords[1:, 0])
        cum = np.concatenate([[0.0], np.cumsum(seglen)])
        k = int(rng.integers(0, 4))
        fracs = sorted([0.0, 1.0] + rng.random(k).tolist() + ([float(cum[1] / cum[-1])] if cum[-1] > 0 else []))
        a, b = G._split_line(coords, cum, fracs), _split_line(coords, cum, fracs)
        assert len(a) == len(b)
        for x, y in zip(a, b):
            assert x.dtype == y.dtype and x.shape == y.shape and x.tobytes() == y.tobytes()


# --------------------------------------------------------------------------------------------- row order
def test_canonical_order_is_byte_identical_under_shuffles(tmp_path):
    rows = rich_rows(random.Random(8))
    base = tmp_path / "c0"
    build_tiles_streaming(write_parquet(rows, tmp_path / "s0.parquet"), base, params=Params(), order="canonical",
                          tile_target_edges=10, workers=1, tuning=TINY, log=Q)
    for s in (1, 2):
        sh = rows[:]
        random.Random(s).shuffle(sh)
        out = tmp_path / f"c{s}"
        build_tiles_streaming(write_parquet(sh, tmp_path / f"s{s}.parquet"), out, params=Params(),
                              order="canonical", tile_target_edges=10, workers=1, log=Q)
        assert same_package(base, out)
    m = json.loads((base / "manifest.json").read_text())
    assert "builder" not in m                       # the default mode: nothing to record, same as the oracle


@pytest.mark.parametrize("seed", [9, 10])
def test_the_oracle_is_byte_identical_under_shuffles_and_equals_the_stream(tmp_path, seed):
    """G2 for both builders: the in-memory builder (graph build 2) is order-independent too, and the
    streaming default equals it on every row order."""
    rows = rich_rows(random.Random(seed))
    pkgs = []
    for s in (None, 4, 5):
        sh = rows[:]
        if s is not None:
            random.Random(s).shuffle(sh)
        _, a, b, _ = oracle_and_stream(tmp_path, sh, f"o{s}", tile_target_edges=10)
        assert same_package(a, b)
        pkgs.append(a)
    assert same_package(pkgs[0], pkgs[1]) and same_package(pkgs[0], pkgs[2])


def test_node_coordinates_are_the_smallest_piece_end(tmp_path):
    """A connector that two segments give different coordinates takes those of the smallest
    (segment id, piece, end), whatever the row order."""
    a = seg("b-seg", [(0.0, 0.0), (0.001, 0.0)], [("n0", 0.0), ("n1", 1.0)])
    b = seg("a-seg", [(0.0010004, 0.0000003), (0.002, 0.0)], [("n1", 0.0), ("n2", 1.0)])
    for rows in ([a, b], [b, a]):
        g = build_graph(write_parquet(rows, tmp_path / "n.parquet"), log=Q)
        assert G.graph_is_current(g)
        ll = sorted(zip(g.node_lat.tolist(), g.node_lon.tolist()))
        assert (0.0000003, 0.0010004) in ll and (0.0, 0.001) not in ll     # n1 from ("a-seg", 0, 0)


def test_legacy_file_order_differs_only_in_row_order_choices(tmp_path):
    """`order="file"` keeps graph build 1's choices (first piece end in file order, sums in edge order). It has
    the same keys, counts and topology as the oracle; only node coordinates, Morton cuts and urban sums may
    differ. The manifest records the mode."""
    rows = rich_rows(random.Random(9))
    pqt = write_parquet(rows, tmp_path / "leg.parquet")
    a, b = tmp_path / "leg-oracle", tmp_path / "leg-file"
    ma = build_tiles_from_parquet(pqt, a, params=Params(), data_version="t", log=Q, tile_target_edges=10)
    mb = build_tiles_streaming(pqt, b, params=Params(), data_version="t", log=Q, workers=1, tuning=TINY,
                               tile_target_edges=10, order="file")
    assert mb["builder"]["order"] == "file" and "builder" not in ma
    same = ("nodes", "edges", "arcs", "bans", "x_edges")      # tiles and ghost arcs follow the Morton cuts
    assert {k: ma["totals"][k] for k in same} == {k: mb["totals"][k] for k in same}

    def keys(root):
        st = TileStore(root)
        return sorted(k for t in range(st.n_tiles) for k in st.load(t).c["edge_key"].tolist())
    assert keys(a) == keys(b)


# --------------------------------------------------------------------------------------------- snap-order
def _order_files(root: Path) -> dict:
    files = {"snap-order.json": (root / "snap-order.json").read_bytes()}
    for f in sorted((root / "snap-order").iterdir()):
        files[f.name] = f.read_bytes()
    return files


@pytest.mark.parametrize("national", [False, True])
def test_streaming_snap_order_is_byte_identical_to_write_snap_order(tmp_path, national):
    """`snap_order=True` writes what `write_snap_order(build_graph(parquet))` writes (index and every tile
    file), without the graph, from many small batches over two input files; the tiles do not change."""
    from opennav.tiles.snap import SnapOrder, write_snap_order
    rows = rich_rows(random.Random(12), n=90)
    one = write_parquet(rows, tmp_path / "one.parquet")
    d = tmp_path / "parts"
    d.mkdir()
    write_parquet(rows[:40], d / "a.parquet")
    write_parquet(rows[40:], d / "b.parquet")
    kw = dict(params=Params(), tile_target_edges=10, data_version="t", log=Q, workers=1, tuning=TINY,
              national=national, anchors=[("fx", (-1, 32, 1, 34))] if national else None)
    ref, new = tmp_path / "ref", tmp_path / "new"
    build_tiles_streaming(one, ref, **kw)
    assert not (ref / "snap-order.json").exists() and not (ref / "snap-order").exists()
    body = write_snap_order(build_graph(one, log=Q), ref)
    m = build_tiles_streaming(d, new, snap_order=True, **kw)
    assert m["build_stats"]["batches"] >= 4 and len(body["tiles"]) >= 4
    assert same_package(ref, new)
    assert _order_files(ref) == _order_files(new)
    assert SnapOrder(TileStore(new)).ranks(0) is not None
    # a rebuild removes the old sidecar (bound to the old manifest, it would fail closed when read)
    build_tiles_streaming(d, new, **{**kw, "data_version": "t2"})
    assert not (new / "snap-order.json").exists() and not (new / "snap-order").exists()


def test_streaming_snap_order_with_workers_and_shuffled_rows(tmp_path):
    """Two worker processes give the same sidecar; a shuffled input gives the same tiles (G2) and the
    sidecar of its own row order (the oracle's edge index is row order by definition)."""
    from opennav.tiles.snap import write_snap_order
    rows = rich_rows(random.Random(13))
    sh = rows[:]
    random.Random(1).shuffle(sh)
    for name, rs in (("a", rows), ("b", sh)):
        pqt = write_parquet(rs, tmp_path / f"{name}.parquet")
        ref, new = tmp_path / f"{name}-ref", tmp_path / f"{name}-new"
        build_tiles_streaming(pqt, ref, params=Params(), tile_target_edges=10, log=Q, workers=1)
        write_snap_order(build_graph(pqt, log=Q), ref)
        build_tiles_streaming(pqt, new, params=Params(), tile_target_edges=10, log=Q, workers=2, snap_order=True,
                              tuning={"batch_rows": 11, "H": 3, "C": 2, "group_edges": 20, "chunk": 7})
        assert same_package(ref, new) and _order_files(ref) == _order_files(new)
    assert same_package(tmp_path / "a-new", tmp_path / "b-new")


# --------------------------------------------------------------------------------------------- national@1
def _traffic_by_key(pkg: Path) -> dict:
    out = {}
    st = TileStore(pkg, verify="full")
    for t in range(st.n_tiles):
        _, c = decode_tile(st.read_bytes(t))
        for i, k in enumerate(c["edge_key"].tolist()):
            out[k] = (float(c["urban"][i]), float(c["inbound"][i]), float(c["dist_core_km"][i]))
    return out


def test_anchored_traffic_reproduces_a_metro_inside_a_larger_package(tmp_path):
    """Design P8: metro A's stored traffic columns are unchanged when a second, denser metro B is in the
    same package (the global normaliser would rescale A by B's density and move the core)."""
    rng = random.Random(12)
    a_rows = rich_rows(rng, n=60, lon0=-0.02, lat0=33.0, prefix="a", conn_prefix="ca")
    b_rows = rich_rows(rng, n=120, lon0=-1.0, lat0=35.0, prefix="b", conn_prefix="cb")
    for r in b_rows:
        r["class"] = "primary" if r["class"] not in G.CLASS_CODE else r["class"]
    alone = tmp_path / "alone"
    build_tiles_streaming(write_parquet(a_rows, tmp_path / "a.parquet"), alone, params=Params(),
                          order="canonical", tile_target_edges=15, workers=1, log=Q)
    mixed_rows = a_rows + b_rows
    random.Random(1).shuffle(mixed_rows)
    both = tmp_path / "both"
    anchor = ("metro-a", (-0.03, 32.99, 0.03, 33.03))
    m = build_tiles_streaming(write_parquet(mixed_rows, tmp_path / "ab.parquet"), both, params=Params(),
                              national=True, anchors=[anchor], tile_target_edges=15, workers=1, tuning=TINY, log=Q)
    ta, tb = _traffic_by_key(alone), _traffic_by_key(both)
    assert ta and set(ta) < set(tb)
    assert all(tb[k] == v for k, v in ta.items())                      # bit-identical columns for A's edges
    outside = [v for k, v in tb.items() if k not in ta]
    assert outside and all(v == (0.0, 0.0, 0.0) for v in outside)        # no traffic model outside anchors
    assert m["builder"]["preset"] == "national@1" and m["traffic_domains"][0]["name"] == "metro-a"
    assert all("proj_lat0" in t for t in m["tiles"])
    # the global normaliser would not have reproduced A (that is why the national preset exists)
    glob = tmp_path / "glob"
    build_tiles_streaming(tmp_path / "ab.parquet", glob, params=Params(), order="canonical", tile_target_edges=15,
                          workers=1, log=Q)
    tg = _traffic_by_key(glob)
    assert any(tg[k] != v for k, v in ta.items())


def test_anchor_masks_match_the_row_rule_and_allow_62_anchors(tmp_path):
    """The vectorised per-batch anchor mask equals `_anchor_mask` row by row (touching edges included), and the
    uint64 mask carries up to 62 anchors: metro A as the last of 62 anchors keeps its traffic columns bit for bit."""
    from opennav.tiles.stream import MAX_ANCHORS, _anchor_mask, _anchor_masks
    rng = random.Random(3)
    anchors = [(f"m{i}", (w, s, w + rng.choice([0.5, 1.0]), s + 0.5))
               for i, (w, s) in enumerate((rng.uniform(-5, 4), rng.uniform(-5, 4)) for _ in range(MAX_ANCHORS))]
    boxes = [None]
    for _ in range(400):
        x0, y0 = rng.uniform(-6, 6), rng.uniform(-6, 6)
        boxes.append({"xmin": x0, "xmax": x0 + rng.choice([0.0, 0.01, 0.7]), "ymin": y0,
                      "ymax": y0 + rng.choice([0.0, 0.01, 0.7])})
    w, s_, e, n = anchors[-1][1]
    boxes.append({"xmin": e, "xmax": e + 1, "ymin": n, "ymax": n + 1})          # touches the last anchor's corner
    got = _anchor_masks(boxes, anchors)
    assert got[0] is None and got[-1] >> MAX_ANCHORS & 1 == 1
    assert got[1:] == [_anchor_mask(b, None, anchors) for b in boxes[1:]]
    assert any(m.bit_length() > 32 for m in got[1:])
    assert _anchor_masks(boxes, []) == [1] * len(boxes)

    rng = random.Random(12)
    a_rows = rich_rows(rng, n=60, lon0=-0.02, lat0=33.0, prefix="a", conn_prefix="ca")
    b_rows = rich_rows(rng, n=120, lon0=-1.0, lat0=35.0, prefix="b", conn_prefix="cb")
    pa_ = write_parquet(a_rows, tmp_path / "a.parquet")
    pab = write_parquet(a_rows + b_rows, tmp_path / "ab.parquet")
    box_a = ("metro-a", (-0.03, 32.99, 0.03, 33.03))
    alone = tmp_path / "alone"
    build_tiles_streaming(pa_, alone, params=Params(), national=True, anchors=[box_a], tile_target_edges=15,
                          workers=1, log=Q)
    far = [(f"far{i}", (100.0 + i, 10.0, 100.5 + i, 10.5)) for i in range(MAX_ANCHORS - 2)]
    many = tmp_path / "many"
    m = build_tiles_streaming(pab, many, params=Params(), national=True,
                              anchors=far + [("metro-b", (-1.05, 34.95, -0.95, 35.05)), box_a],
                              tile_target_edges=15, workers=1, tuning=TINY, log=Q)
    assert [d["name"] for d in m["traffic_domains"]][-1] == "metro-a" and len(m["traffic_domains"]) == MAX_ANCHORS
    ta, tm = _traffic_by_key(alone), _traffic_by_key(many)
    assert ta and all(tm[k] == v for k, v in ta.items())
    assert any(v != (0.0, 0.0, 0.0) for k, v in tm.items() if k not in ta)    # metro B (bit 61) has traffic too
    with pytest.raises(ValueError, match="at most 62"):
        build_tiles_streaming(pab, tmp_path / "x", national=True, anchors=far + [box_a] * 3, log=Q)


def test_input_is_read_without_pre_buffering(tmp_path, monkeypatch):
    """The driver reads the input with pre_buffer=False: pre-buffering keeps every column chunk read so far for
    the life of the ParquetFile, so driver memory grew with the input (13.7 GB on the Lower 48)."""
    import pyarrow.parquet as pq
    import opennav.tiles.stream as S
    seen = []
    real = pq.ParquetFile

    class Spy(real):
        def __init__(self, *a, **k):
            seen.append(k.get("pre_buffer"))
            super().__init__(*a, **k)
    monkeypatch.setattr(S.pq, "ParquetFile", Spy)
    pqt = write_parquet(fixture_rows(), tmp_path / "s.parquet")
    build_tiles_streaming(pqt, tmp_path / "p", tile_target_edges=10, workers=1, tuning=TINY, log=Q)
    batch_reads = [k for k in seen if k is not None]
    assert batch_reads and all(k is False for k in batch_reads)


def test_bad_options_are_refused(tmp_path):
    pqt = write_parquet(fixture_rows(), tmp_path / "s.parquet")
    with pytest.raises(ValueError):
        build_tiles_streaming(pqt, tmp_path / "x", order="random", log=Q)
    with pytest.raises(ValueError):
        build_tiles_streaming(pqt, tmp_path / "x", traffic="anchored", log=Q)


# --------------------------------------------------------------------------------------------- CLI
def test_cli_build_streaming_then_verify(tmp_path, capsys):
    pqt = write_parquet(fixture_rows(), tmp_path / "s.parquet")
    old, new = tmp_path / "old", tmp_path / "new"
    assert tiles_main(["build", str(pqt), str(old), "--tile-edges", "10"]) == 0
    assert tiles_main(["build-streaming", str(pqt), str(new), "--tile-edges", "10", "--workers", "1",
                       "--memory-mb", "256"]) == 0
    assert tiles_main(["verify", str(new)]) == 0
    assert "ok:" in capsys.readouterr().out
    assert same_package(old, new)
    assert not (new / "snap-order.json").exists()
    so = tmp_path / "so"
    assert tiles_main(["build-streaming", str(pqt), str(so), "--tile-edges", "10", "--workers", "1",
                       "--snap-order"]) == 0
    assert same_package(old, so) and (so / "snap-order.json").exists()
    nat = tmp_path / "nat"
    assert tiles_main(["build-streaming", str(pqt), str(nat), "--tile-edges", "10", "--workers", "1", "--national",
                       "--anchor", "fx=-1,32,1,34"]) == 0
    assert json.loads((nat / "manifest.json").read_text())["builder"]["preset"] == "national@1"
    af = tmp_path / "anchors.txt"
    af.write_text("# comment\n\nfy=-1,32,0,34  # west half\nfz=0,32,1,34\n", encoding="utf-8")
    nat2 = tmp_path / "nat2"
    assert tiles_main(["build-streaming", str(pqt), str(nat2), "--tile-edges", "10", "--workers", "1", "--national",
                       "--anchor", "fx=-1,32,1,34", "--anchors-file", str(af)]) == 0
    doms = json.loads((nat2 / "manifest.json").read_text())["traffic_domains"]
    assert [d["name"] for d in doms] == ["fx", "fy", "fz"]
    from opennav.tiles.__main__ import read_anchors
    assert len(read_anchors(Path(__file__).parents[1] / "benchmarks" / "national" / "us-anchors.txt")) == 50
