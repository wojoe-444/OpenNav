"""Streaming CSV batch routing: synthetic engines and fake routers only; no network or region data."""
from __future__ import annotations

import csv
import io
import socket
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from opennav import batch, cli
from opennav.batch import BatchError, BatchStats, Header, run_batch, run_batch_files
from opennav.engine import Engine
from opennav.engine.graph import PRIMARY, RoadGraph, bearing, haversine
from opennav.engine.profile import Params
from opennav.providers.base import ProviderError

HEADER = "id,origin_lat,origin_lon,destination_lat,destination_lon,departure"
GOOD = "t1,33.9,-84.4,33.7,-84.3,2026-11-18T08:00:00-05:00"


def fake_route(eng, o, d, when):
    return (abs(d[0] - o[0]) * 111_000.0, 600.0 + when.hour)


def no_engine(points):
    return "engine"


def run(text: str, route_fn=fake_route, engine_fn=no_engine):
    out = io.StringIO()
    stats = run_batch(io.StringIO(text), lambda: out, route_fn, engine_fn)
    return stats, list(csv.reader(io.StringIO(out.getvalue())))


def rows(*lines: str) -> str:
    return "\n".join((HEADER, *lines)) + "\n"


# ---- output contract
def test_one_output_row_per_input_in_order_with_header():
    stats, out = run(rows(GOOD, "t0,33.9,-84.4,33.8,-84.3,2026-11-18T09:00:00-05:00"))
    assert out[0] == ["id", "distance_m", "duration_s", "error"]
    assert [r[0] for r in out[1:]] == ["t1", "t0"]  # input order, not sorted
    assert out[1] == ["t1", "22200.0", "608.0", ""]
    assert out[2][2] == "609.0"
    assert (stats.rows, stats.routed, stats.failed) == (2, 2, 0)


def test_columns_may_be_reordered_and_extras_ignored():
    text = ("departure,note,id,destination_lon,destination_lat,origin_lon,origin_lat\n"
            "2026-11-18T08:00:00-05:00,x,r9,-84.3,33.7,-84.4,33.9\n")
    _, out = run(text)
    assert out[1] == ["r9", "22200.0", "608.0", ""]


def test_departure_offsets_are_required_and_z_is_accepted():
    _, out = run(rows(
        "a,33.9,-84.4,33.7,-84.3,2026-11-18T08:00:00",       # naive
        "b,33.9,-84.4,33.7,-84.3,2026-11-18",                # date only
        "c,33.9,-84.4,33.7,-84.3,2026-11-18T13:00:00Z",      # UTC
        "d,33.9,-84.4,33.7,-84.3,"))
    errs = [r[3] for r in out[1:]]
    assert "no UTC offset" in errs[0] and "no UTC offset" in errs[1]
    assert errs[2] == "" and out[3][1] == "22200.0"
    assert "departure is empty" in errs[3]


@pytest.mark.parametrize("line,fragment", [
    ("m1,abc,-84.4,33.7,-84.3,2026-11-18T08:00:00-05:00", "origin_lat 'abc' is not a number"),
    ("m2,nan,-84.4,33.7,-84.3,2026-11-18T08:00:00-05:00", "not finite"),
    ("m3,33.9,inf,33.7,-84.3,2026-11-18T08:00:00-05:00", "not finite"),
    ("m4,91,-84.4,33.7,-84.3,2026-11-18T08:00:00-05:00", "outside -90 to 90"),
    ("m5,33.9,-84.4,33.7,-181,2026-11-18T08:00:00-05:00", "outside -180 to 180"),
    ("m6,33.9,,33.7,-84.3,2026-11-18T08:00:00-05:00", "origin_lon '' is not a number"),
    ("m7,33.9,-84.4,33.7,-84.3,tomorrow-ish", "not an ISO 8601"),
    ("m8,33.9,-84.4,33.7,-84.3", "expected 6 fields, got 5"),
    ("m9,33.9,-84.4,33.7,-84.3,2026-11-18T08:00:00-05:00,extra", "expected 6 fields, got 7"),
])
def test_malformed_rows_fail_in_place_and_never_count_as_routes(line, fragment):
    stats, out = run(rows(GOOD, line, "t3,33.9,-84.4,33.7,-84.3,2026-11-18T08:00:00-05:00"))
    assert len(out) == 4  # header + one row per input
    bad = out[2]
    assert bad[0] == line.split(",")[0] and bad[1] == bad[2] == "" and fragment in bad[3]
    assert out[1][3] == out[3][3] == ""  # neighbours unaffected
    assert (stats.routed, stats.failed) == (2, 1)


def test_quoted_ids_blank_lines_and_embedded_newlines_round_trip():
    text = HEADER + '\n"a,""b""\nc",33.9,-84.4,33.7,-84.3,2026-11-18T08:00:00-05:00\n\n\n' \
        + "﻿zz,33.9,-84.4,33.7,-84.3,2026-11-18T08:00:00-05:00\n"
    stats, out = run(text)
    assert [r[0] for r in out[1:]] == ['a,"b"\nc', "﻿zz"]
    assert stats.rows == 2


def test_header_problems_are_fatal_and_create_no_output(tmp_path):
    for text, fragment in [("", "empty"), ("id,origin_lat\n1,2\n", "missing column"),
                           (HEADER + ",id\n", "repeats column")]:
        src, dst = tmp_path / "in.csv", tmp_path / "out.csv"
        src.write_text(text)
        with pytest.raises(BatchError, match=fragment):
            run_batch_files(str(src), str(dst), fake_route, no_engine)
        assert not dst.exists()


def test_bom_in_header_is_ignored(tmp_path):
    src, dst = tmp_path / "in.csv", tmp_path / "out.csv"
    src.write_bytes(("﻿" + rows(GOOD)).encode("utf-8"))
    assert run_batch_files(str(src), str(dst), fake_route, no_engine).routed == 1


# ---- routing failures
def test_router_failures_are_row_errors_not_routes():
    def route(eng, o, d, when):
        if o[0] == 10:
            raise ProviderError("no route found")
        if o[0] == 11:
            raise RuntimeError("boom")
        if o[0] == 12:
            return (float("nan"), 5.0)
        if o[0] == 13:
            return None
        return (1000.0, 60.0)
    lines = [f"r{lat},{lat},-84.4,33.7,-84.3,2026-11-18T08:00:00-05:00" for lat in (10, 11, 12, 13, 14)]
    stats, out = run(rows(*lines), route_fn=route)
    errs = [r[3] for r in out[1:]]
    assert errs[0] == "no route found"
    assert errs[1].startswith("routing failed: RuntimeError: boom")
    assert "non-finite" in errs[2] and "no (distance, duration)" in errs[3]
    assert out[5][1:] == ["1000.0", "60.0", ""]
    assert (stats.routed, stats.failed) == (1, 4)
    assert all(r[1] == r[2] == "" for r in out[1:5])


def test_uncovered_region_is_a_row_error():
    def engine_fn(points):
        raise ValueError(f"no configured region covers {points}")
    _, out = run(rows(GOOD), engine_fn=engine_fn)
    assert out[1][1] == "" and "no configured region covers" in out[1][3]


def test_bad_input_midstream_stops_with_error_after_earlier_rows(tmp_path):
    src, dst = tmp_path / "in.csv", tmp_path / "out.csv"
    good = [f"r{i},33.9,-84.4,33.7,-84.3,2026-11-18T08:00:00-05:00" for i in range(2000)]  # > one read buffer
    src.write_bytes(rows(*good).encode() + b"\xff\xfe,1,2,3,4,5\n")
    with pytest.raises(BatchError, match="not valid UTF-8"):
        run_batch_files(str(src), str(dst), fake_route, no_engine)
    got = list(csv.reader(dst.open(newline="", encoding="utf-8")))
    assert got[0][0] == "id" and 1 < len(got) <= 2001  # what was routed before the bad bytes is kept, in order
    assert [r[0] for r in got[1:]] == [f"r{i}" for i in range(len(got) - 1)]


# ---- streaming
def test_results_are_produced_lazily_one_input_at_a_time():
    pulled = []

    def source():
        for i in range(1000):
            pulled.append(i)
            yield [f"r{i}", "33.9", "-84.4", "33.7", "-84.3", "2026-11-18T08:00:00-05:00"]

    header = Header(list(batch.INPUT_COLUMNS))
    it = batch.iter_results(source(), header, fake_route, no_engine, BatchStats())
    assert pulled == []
    assert next(it)[0] == "r0" and pulled == [0]
    assert next(it)[0] == "r1" and pulled == [0, 1]


def test_output_is_flushed_per_row():
    class Spy(io.StringIO):
        flushes = 0

        def flush(self):
            Spy.flushes += 1
            super().flush()

    out = Spy()
    run_batch(io.StringIO(rows(GOOD, GOOD, GOOD)), lambda: out, fake_route, no_engine)
    assert Spy.flushes >= 3


def test_large_input_streams_through_in_order():
    n = 5000
    text = rows(*[f"r{i},33.9,-84.4,33.7,-84.3,2026-11-18T08:00:00-05:00" for i in range(n)])
    stats, out = run(text)
    assert [r[0] for r in out[1:]] == [f"r{i}" for i in range(n)] and stats.routed == n


# ---- offline guarantee
def test_missing_prebuilt_region_never_builds_or_downloads(tmp_path, monkeypatch):
    from opennav.data import overture
    from opennav.data import regions
    import opennav.engine as engine_mod

    def forbidden(*a, **k):
        raise AssertionError("network or build attempted")

    monkeypatch.setattr(overture, "fetch_segments", forbidden)
    monkeypatch.setattr(overture, "fetch_addresses", forbidden)
    monkeypatch.setattr(engine_mod, "ensure_region", forbidden)
    monkeypatch.setattr(engine_mod.Engine, "load", classmethod(lambda cls, *a, **k: forbidden()))
    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(regions, "data_dir", lambda: tmp_path)  # an empty data dir: nothing prebuilt
    _, out = run(rows(GOOD), route_fn=fake_route, engine_fn=batch.prebuilt_engine)
    assert out[1][1] == out[1][2] == "" and "not prebuilt" in out[1][3]
    _, out = run(rows("far,10,10,11,11,2026-11-18T08:00:00-05:00"), engine_fn=batch.prebuilt_engine)
    assert "no configured region covers" in out[1][3]


def test_prebuilt_engine_uses_cached_graph_without_building(tmp_path, monkeypatch):
    from opennav.data import regions
    import opennav.engine as engine_mod
    monkeypatch.setattr(regions, "data_dir", lambda: tmp_path)
    graph = tmp_path / "regions" / "atlanta" / "graph.pkl"
    graph.parent.mkdir(parents=True)
    graph.write_bytes(b"x")
    marker = object()
    monkeypatch.setattr(engine_mod.Engine, "load", classmethod(lambda cls, name, *a, **k: (name, marker)))
    assert batch.prebuilt_engine([(33.9, -84.4), (33.7, -84.3)]) == ("atlanta", marker)


# ---- CLI and output safety
def test_cli_writes_output_and_reports_counts(tmp_path, monkeypatch, capsys):
    src, dst = tmp_path / "in.csv", tmp_path / "out.csv"
    src.write_text(rows(GOOD, "bad,x,1,2,3,2026-11-18T08:00:00-05:00"))
    monkeypatch.setattr(batch, "default_route_fn", lambda: fake_route)
    monkeypatch.setattr(batch, "prebuilt_engine", no_engine)
    assert cli.main(["batch", str(src), str(dst)]) == 0
    assert "2 rows, 1 routed, 1 failed" in capsys.readouterr().err
    got = list(csv.reader(dst.open(newline="")))
    assert got[1] == ["t1", "22200.0", "608.0", ""] and got[2][3].startswith("origin_lat")


def test_cli_refuses_to_overwrite_and_leaves_existing_files_alone(tmp_path, capsys):
    src, dst = tmp_path / "in.csv", tmp_path / "out.csv"
    src.write_text(rows(GOOD))
    dst.write_text("precious")
    assert cli.main(["batch", str(src), str(dst)]) == 2
    assert "refusing to overwrite" in capsys.readouterr().err
    assert dst.read_text() == "precious"
    assert cli.main(["batch", str(src), str(src)]) == 2  # INPUT as OUTPUT
    assert src.read_text() == rows(GOOD)


def test_cli_errors(tmp_path, capsys):
    assert cli.main(["batch", str(tmp_path / "nope.csv"), str(tmp_path / "o.csv")]) == 2
    assert "input file not found" in capsys.readouterr().err
    src = tmp_path / "in.csv"
    src.write_text(rows(GOOD))
    assert cli.main(["batch", str(src), str(tmp_path / "missing_dir" / "o.csv")]) == 2
    assert "cannot create output" in capsys.readouterr().err
    assert not (tmp_path / "missing_dir").exists()


def test_cli_streams_stdin_to_stdout(monkeypatch, capsys):
    monkeypatch.setattr(batch, "default_route_fn", lambda: fake_route)
    monkeypatch.setattr(batch, "prebuilt_engine", no_engine)
    monkeypatch.setattr("sys.stdin", io.StringIO(rows(GOOD)))
    assert cli.main(["batch", "-", "-"]) == 0
    cap = capsys.readouterr()
    assert cap.out.splitlines() == ["id,distance_m,duration_s,error", "t1,22200.0,608.0,"]
    assert "1 routed" in cap.err  # counts never mix into the CSV stream


# ---- parity with the interactive router
A, B, C = (40.000, -75.000), (40.000, -74.990), (40.010, -74.990)


def tiny_graph() -> RoadGraph:
    nodes: dict[tuple, int] = {}
    src, dst, geoms = [], [], []
    for a, b in ((A, B), (B, C)):
        ia, ib = nodes.setdefault(a, len(nodes)), nodes.setdefault(b, len(nodes))
        src += [ia, ib]
        dst += [ib, ia]
        geoms += [np.array([a, b]), np.array([b, a])]
    ll = np.array(list(nodes))
    n = len(src)
    geom = np.concatenate(geoms)
    off = np.arange(0, 2 * n + 1, 2)
    start, end = geom[off[:-1]], geom[off[1:] - 1]
    return RoadGraph(
        node_lat=ll[:, 0], node_lon=ll[:, 1], src=np.array(src), dst=np.array(dst),
        length_m=haversine(start[:, 0], start[:, 1], end[:, 0], end[:, 1]),
        cls=np.full(n, PRIMARY, dtype=np.int64), flags=np.zeros(n, dtype=np.int64),
        speed_limit_kph=np.full(n, 80.0), name_idx=np.full(n, -1), ref_idx=np.full(n, -1),
        seg_idx=np.arange(n) // 2, piece_idx=np.zeros(n, dtype=np.int64),
        forward=np.arange(n) % 2 == 0, geom_off=off, geom=geom,
        bearing_start=bearing(start[:, 0], start[:, 1], end[:, 0], end[:, 1]),
        bearing_end=bearing(end[:, 0], end[:, 1], start[:, 0], start[:, 1]),
    )


PARITY_LINES = [
    "peak,40.0000,-74.9995,40.0095,-74.9900,2026-11-16T08:00:00-05:00",    # Monday AM peak
    "night,40.0000,-74.9995,40.0095,-74.9900,2026-11-17T02:30:00-05:00",   # off-peak
    "utc,40.0000,-74.9995,40.0095,-74.9900,2026-11-16T13:00:00Z",           # Z form: wall clock 13:00
    "bad,95,-74.9995,40.0095,-74.9900,2026-11-16T13:00:00Z",
]


def test_batch_matches_route_points_row_for_row():
    from opennav.providers import OpenNavProvider
    eng = Engine(tiny_graph(), Params())
    stats, out = run(rows(*PARITY_LINES), route_fn=batch.baseline_route, engine_fn=lambda pts: eng)
    assert [r[0] for r in out[1:]] == ["peak", "night", "utc", "bad"]
    prov = OpenNavProvider()
    for line, row in zip(PARITY_LINES[:3], out[1:4]):
        f = line.split(",")
        o, d = (float(f[1]), float(f[2])), (float(f[3]), float(f[4]))
        when = datetime.fromisoformat(f[5].replace("Z", "+00:00"))
        from opennav.models import RouteRequest
        req = RouteRequest(origin=f"{o[0]},{o[1]}", destination=f"{d[0]},{d[1]}", departure=when, alternatives=False)
        best = prov.route_points(eng, req, o, d).best
        assert row[3] == "" and float(row[1]) == pytest.approx(best.distance_m, abs=0.05)
        assert float(row[2]) == pytest.approx(best.duration_s, abs=0.05)
    assert out[4][1] == out[4][2] == "" and "outside -90 to 90" in out[4][3]
    assert (stats.routed, stats.failed) == (3, 1)
    assert float(out[1][2]) > float(out[2][2])  # the traffic model sees the departure wall clock


def test_departure_wall_clock_follows_the_given_offset():
    eng = Engine(tiny_graph(), Params())
    # Same instant, different offsets: the model reads each one's own wall clock.
    _, out = run(rows("e,40.0000,-74.9995,40.0095,-74.9900,2026-11-16T08:00:00-05:00",
                      "u,40.0000,-74.9995,40.0095,-74.9900,2026-11-16T13:00:00+00:00"),
                 route_fn=batch.baseline_route, engine_fn=lambda pts: eng)
    assert out[1][2] != out[2][2]


def test_fast_path_matches_baseline_when_available():
    summary = pytest.importorskip("opennav.engine.summary")
    eng = Engine(tiny_graph(), Params())
    when = datetime(2026, 11, 16, 8, 0, tzinfo=timezone(timedelta(hours=-5)))
    o, d = (40.0, -74.9995), (40.0095, -74.99)
    got = summary.route_summary(eng, o, d, when)
    want = batch.baseline_route(eng, o, d, when)
    assert got[0] == pytest.approx(want[0], abs=0.05) and got[1] == pytest.approx(want[1], abs=0.05)
    assert batch.default_route_fn() is summary.route_summary
