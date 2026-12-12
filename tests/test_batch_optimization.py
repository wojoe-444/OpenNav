"""Bounded grouping and shared-origin search for `opennav batch` (#59): offline, synthetic graphs only."""
from __future__ import annotations

import csv
import io
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import numpy as np
import pytest
from scipy.sparse import csr_matrix

from opennav import batch, cli
from opennav.batch import BatchError, BatchStats, Header, run_batch, run_batch_files
from opennav.engine import batch_search
from opennav.engine.batch_search import shared_origin_summaries, weights_key
from opennav.engine.profile import CostModel, Params
from opennav.engine.search import Router
from opennav.engine.summary import route_summary

from test_batch import GOOD, HEADER, fake_route, no_engine, rows
from test_engine import network

EST = timezone(timedelta(hours=-5))
PEAK = datetime(2026, 11, 18, 8, 15, tzinfo=EST)  # Wednesday AM peak


@pytest.fixture()
def traffic(monkeypatch):
    """Time- and edge-dependent congestion, so a search run with the wrong weights would show."""
    def factor(self, when):
        scale = 1.0 + 0.5 * (when.hour % 12) / 12.0
        return scale * (1.0 + 0.15 * (np.arange(self.g.n_edges) % 7))
    monkeypatch.setattr(CostModel, "traffic_factor", factor)


@pytest.fixture()
def eng(tmp_path, traffic):
    g = network(tmp_path)
    model = CostModel(g, Params())
    router = Router(g, model)
    snap = router.snap

    def limited_snap(lat, lon, *a, **k):  # the test graph has no snap radius; give (10, 10) "no road nearby"
        if lat > 5:
            raise ValueError(f"no drivable road near {lat},{lon}")
        return snap(lat, lon, *a, **k)
    router.snap = limited_snap
    return SimpleNamespace(graph=g, model=model, router=router)


# Spread over the six-node test network (lat 0..0.01, lon 0..0.02), incl. points on every segment.
POINTS = [(0.01, 0.0), (0.01, 0.002), (0.01, 0.005), (0.01, 0.01), (0.01, 0.015), (0.01, 0.02),
          (0.0, 0.0), (0.0, 0.004), (0.0, 0.01), (0.0, 0.016), (0.0, 0.02),
          (0.005, 0.01), (0.005, 0.02), (0.005, 0.0), (0.009, 0.009), (0.001, 0.011)]


def _summary_or_none(eng, o, d, when):
    try:
        return route_summary(eng, o, d, when)
    except ValueError:
        return None


# ---- the shared search itself
def test_shared_search_equals_route_summary_exactly(eng):
    hits = 0
    for o in POINTS:
        dests = [p for p in POINTS if p != o]
        shared = shared_origin_summaries(eng, o, PEAK, dests)
        for d, got in zip(dests, shared):
            if got is None:
                continue  # a decline is always allowed; a different answer never is
            assert got == route_summary(eng, o, d, PEAK), (o, d)
            hits += 1
    assert hits > 100  # the test would pass vacuously if everything were declined


@pytest.mark.parametrize("when", [
    datetime(2026, 11, 18, 8, 15, 59, tzinfo=EST),                 # seconds are not read
    datetime(2026, 11, 18, 13, 15, tzinfo=timezone.utc),           # same instant as PEAK, other wall clock
    datetime(2026, 11, 18, 8, 15, tzinfo=timezone(timedelta(hours=-8))),  # same wall clock, other offset
    datetime(2026, 11, 22, 3, 0, tzinfo=EST),                      # Sunday night
])
def test_shared_result_is_independent_of_which_departure_of_the_group_is_used(eng, when):
    o, dests = POINTS[1], POINTS[2:12]
    got = shared_origin_summaries(eng, o, when, dests)
    for d, g in zip(dests, got):
        if g is not None:
            assert g == route_summary(eng, o, d, when)


def test_weights_key_matches_what_the_router_caches(eng):
    for when in (PEAK, datetime(2026, 11, 22, 3, 7, 41, tzinfo=EST), datetime(2026, 1, 1, 23, 59, tzinfo=timezone.utc)):
        route_summary(eng, POINTS[0], POINTS[5], when)
        assert eng.router._cache_key == (*weights_key(when), True)
    # Same key => same weights; different minute => different key.
    assert weights_key(PEAK) == weights_key(PEAK.replace(second=30, microsecond=5))
    assert weights_key(PEAK) != weights_key(PEAK + timedelta(minutes=1))
    assert weights_key(PEAK) != weights_key(PEAK + timedelta(days=1))


def test_one_dijkstra_serves_the_whole_group(eng, monkeypatch):
    calls = []
    real = batch_search.dijkstra
    monkeypatch.setattr(batch_search, "dijkstra", lambda *a, **k: calls.append(1) or real(*a, **k))
    got = shared_origin_summaries(eng, POINTS[0], PEAK, POINTS[3:12])
    assert sum(g is not None for g in got) >= 5 and len(calls) == 1


def test_destination_on_the_origins_edge_is_declined(eng):
    o = (0.0, 0.0030)
    near = (0.0, 0.0045)  # same road piece as the origin, ahead and behind
    assert shared_origin_summaries(eng, o, PEAK, [near, (0.0, 0.0010)]) == [None, None]
    assert route_summary(eng, o, near, PEAK)  # the per-row path still answers it


def test_unusable_destinations_are_declined_not_guessed(eng):
    nowhere = (10.0, 10.0)  # no drivable road: snap fails
    got = shared_origin_summaries(eng, POINTS[0], PEAK, [nowhere, POINTS[5]])
    assert got[0] is None and got[1] == route_summary(eng, POINTS[0], POINTS[5], PEAK)
    assert shared_origin_summaries(eng, nowhere, PEAK, [POINTS[5]]) == [None]


def test_unreachable_destination_is_declined(tmp_path, traffic):
    from test_engine import ONE_WAY, S, _graph, seg
    P = {"P": (0, 0), "Q": (S, 0), "R": (2 * S, 0)}
    g = _graph(tmp_path, [seg("PQ", [P["P"], P["Q"]], [("P", 0), ("Q", 1)], access=ONE_WAY),
                          seg("QR", [P["Q"], P["R"]], [("Q", 0), ("R", 1)], access=ONE_WAY)])
    model = CostModel(g, Params())
    e = SimpleNamespace(graph=g, model=model, router=Router(g, model))
    o, behind, ahead = (0.0, S * 1.5), (0.0, S * 0.5), (0.0, S * 1.8)
    got = shared_origin_summaries(e, o, PEAK, [behind, ahead])
    assert got[0] is None  # one-way streets: cannot get back
    assert got[1] == route_summary(e, o, ahead, PEAK) or got[1] is None
    with pytest.raises(ValueError):
        route_summary(e, o, behind, PEAK)


def test_exception_inside_the_search_declines_everything(eng, monkeypatch):
    monkeypatch.setattr(eng.router, "_weights", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert shared_origin_summaries(eng, POINTS[0], PEAK, POINTS[3:6]) == [None] * 3


def test_engine_without_router_internals_is_unsupported():
    assert not batch_search.supported(SimpleNamespace(graph=SimpleNamespace(length_m=1), router=object()))
    assert not batch_search.supported(object())


def test_exact_cost_ties_are_declined(tmp_path, traffic):
    """A square with equal sides and a destination reachable equally well through either of its
    two directed edges: nothing but heap order would pick one, so the trip is left to route_summary."""
    from test_engine import S, _graph, seg
    P = {"A": (0, 0), "B": (0, S), "C": (S, 0), "D": (S, S)}
    g = _graph(tmp_path, [seg("AB", [P["A"], P["B"]], [("A", 0), ("B", 1)]),
                          seg("AC", [P["A"], P["C"]], [("A", 0), ("C", 1)]),
                          seg("BD", [P["B"], P["D"]], [("B", 0), ("D", 1)]),
                          seg("CD", [P["C"], P["D"]], [("C", 0), ("D", 1)])])
    model = CostModel(g, Params())
    e = SimpleNamespace(graph=g, model=model, router=Router(g, model))
    # Force exact equality: every edge costs the same and every turn is free, so both sides tie exactly.
    e.router.turn_route = np.zeros_like(e.router.turn_route)
    model.edge_times = lambda when, traffic=True: np.full(g.n_edges, 10.0)
    e.router._cache_key = None
    got = shared_origin_summaries(e, (S * 0.5, 0.0), PEAK, [(S * 0.5, S)])  # AB midpoint -> CD midpoint
    assert got == [None]


def test_path_tie_check_is_wired_into_the_decision(eng, monkeypatch):
    o, dests = POINTS[1], POINTS[2:10]
    assert sum(g is not None for g in shared_origin_summaries(eng, o, PEAK, dests)) >= 4
    monkeypatch.setattr(batch_search, "_has_tie", lambda *a: True)
    assert shared_origin_summaries(eng, o, PEAK, dests) == [None] * len(dests)


def test_has_tie_sees_a_second_predecessor_at_equal_cost():
    # nodes 0..3: 0->1 (1.0), 0->2 (1.0), 1->3 (1.0), 2->3 (1.0): node 3 is reached two ways at cost 2
    A = csr_matrix(([1.0, 1.0, 1.0, 1.0], ([0, 0, 1, 2], [1, 2, 3, 3])), shape=(4, 4))
    dist = np.array([0.0, 1.0, 1.0, 2.0])
    pred = np.array([-9999, 0, 0, 1])
    assert batch_search._has_tie(A.tocsc(), dist, pred, np.array([3, 1]))
    A2 = csr_matrix(([1.0, 1.0, 1.0, 1.5], ([0, 0, 1, 2], [1, 2, 3, 3])), shape=(4, 4))
    assert not batch_search._has_tie(A2.tocsc(), dist, pred, np.array([3, 1]))
    assert batch_search._has_tie(A.tocsc(), dist, pred, np.array([], dtype=np.int64))  # nothing to prove: unsafe


# ---- grouping in the batch runner
H = batch.Header(list(batch.INPUT_COLUMNS))


def line(rid, o, d, when="2026-11-18T08:15:00-05:00"):
    return f"{rid},{o[0]},{o[1]},{d[0]},{d[1]},{when}"


def run_modes(text, eng, window, **kw):
    """(stats, output rows) for the streaming and the grouped run over the same input."""
    res = []
    for w in (0, window):
        out = io.StringIO()
        stats = run_batch(io.StringIO(text), lambda out=out: out, None, lambda pts: eng, window=w, **kw)
        res.append((stats, out.getvalue()))
    return res


def test_grouped_output_is_byte_identical_to_streaming(eng):
    lines = []
    for i, d in enumerate(POINTS * 3):
        o = POINTS[i % 3]  # three origins interleaved, so groups are not adjacent
        when = "2026-11-18T08:15:00-05:00" if i % 4 else "2026-11-18T08:15:42-05:00"
        lines.append(line(f"r{i}", o, d, when))
    lines.insert(5, "bad,x,1,2,3,2026-11-18T08:15:00-05:00")
    lines.insert(9, line("far", (10.0, 10.0), POINTS[2]))
    (s0, streamed), (s1, grouped) = run_modes(rows(*lines), eng, window=1000)
    assert grouped == streamed
    assert (s1.rows, s1.routed, s1.failed) == (s0.rows, s0.routed, s0.failed)
    assert s0.shared == 0 and s1.shared > 20  # the optimization really ran


@pytest.mark.parametrize("window", [1, 2, 3, 7, 1000])
def test_every_window_size_gives_the_same_bytes(eng, window):
    lines = [line(f"r{i}", POINTS[i % 2], POINTS[(i * 5) % len(POINTS)]) for i in range(40)]
    (_, streamed), (_, grouped) = run_modes(rows(*lines), eng, window)
    assert grouped == streamed


def test_duplicate_ids_keep_input_order_and_their_own_results(eng):
    lines = [line("dup", POINTS[0], POINTS[5]), line("x", POINTS[0], POINTS[3]), line("dup", POINTS[0], POINTS[9]),
             line("dup", POINTS[1], POINTS[5]), line("dup", POINTS[0], POINTS[5])]
    (_, streamed), (stats, grouped) = run_modes(rows(*lines), eng, 100)
    assert grouped == streamed
    got = list(csv.reader(io.StringIO(grouped)))
    assert [r[0] for r in got[1:]] == ["dup", "x", "dup", "dup", "dup"]
    assert got[1][1:] == got[5][1:] and got[1][1:] != got[3][1:]  # same trip twice, a different one between
    assert stats.shared >= 3


def test_groups_split_by_origin_by_departure_minute_and_by_engine(eng):
    seen = []

    def spy(engine, origin, departure, dests):
        seen.append((id(engine), origin, weights_key(departure), len(dests)))
        return [None] * len(dests)

    other = SimpleNamespace(graph=eng.graph, model=eng.model, router=eng.router)
    engines = {POINTS[7]: other}
    lines = [line("a", POINTS[0], POINTS[5]), line("b", POINTS[0], POINTS[6]),
             line("c", POINTS[0], POINTS[5], "2026-11-18T08:16:00-05:00"),
             line("d", POINTS[0], POINTS[6], "2026-11-18T08:16:30-05:00"),
             line("e", POINTS[1], POINTS[5]), line("f", POINTS[1], POINTS[5], "2026-11-19T08:15:00-05:00"),
             line("g", POINTS[7], POINTS[8]), line("h", POINTS[7], POINTS[9])]
    out = io.StringIO()
    run_batch(io.StringIO(rows(*lines)), lambda: out, route_summary,
              lambda pts: engines.get(pts[0], eng), window=50, shared_fn=spy)
    sizes = sorted((s[3], s[1]) for s in seen)
    # a+b share, c+d share (same minute, different seconds), e and f are alone, g+h share (own engine)
    assert sizes == sorted([(2, POINTS[0]), (2, POINTS[0]), (2, POINTS[7])]) and len(seen) == 3
    assert len({s[0] for s in seen}) == 2


def test_declines_and_bad_shared_answers_fall_back_to_the_per_row_result(eng):
    lines = [line(f"r{i}", POINTS[0], POINTS[i + 2]) for i in range(8)]
    text = rows(*lines)
    _, baseline = run_modes(text, eng, 10)[0]
    for name, fn in {
        "declines": lambda e, o, w, ds: [None] * len(ds),
        "wrong length": lambda e, o, w, ds: [(1.0, 1.0)],
        "raises": lambda e, o, w, ds: 1 / 0,
        "non-finite": lambda e, o, w, ds: [(float("nan"), 1.0)] * len(ds),
        "negative": lambda e, o, w, ds: [(-1.0, 1.0)] * len(ds),
        "garbage": lambda e, o, w, ds: ["x"] * len(ds),
    }.items():
        out = io.StringIO()
        stats = run_batch(io.StringIO(text), lambda out=out: out, None, lambda pts: eng, window=10, shared_fn=fn)
        assert out.getvalue() == baseline, name
        assert stats.shared == 0, name


def test_partial_declines_mix_shared_and_per_row_answers(eng):
    lines = [line(f"r{i}", POINTS[0], POINTS[i + 2]) for i in range(8)]
    text = rows(*lines)

    def half(e, o, w, ds):
        full = shared_origin_summaries(e, o, w, ds)
        return [x if i % 2 else None for i, x in enumerate(full)]

    out = io.StringIO()
    stats = run_batch(io.StringIO(text), lambda: out, None, lambda pts: eng, window=10, shared_fn=half)
    assert out.getvalue() == run_modes(text, eng, 10)[0][1]
    assert 0 < stats.shared < 8


def test_row_errors_stay_in_place_inside_groups(eng):
    def engine_fn(pts):
        if pts[1] == POINTS[9]:
            raise ValueError("no configured region covers x")
        return eng

    lines = [line("a", POINTS[0], POINTS[5]), "short,1,2", line("b", POINTS[0], POINTS[9]),
             line("c", POINTS[0], POINTS[3]), line("d", POINTS[0], (10.0, 10.0))]
    out = io.StringIO()
    stats = run_batch(io.StringIO(rows(*lines)), lambda: out, None, engine_fn, window=3)
    got = list(csv.reader(io.StringIO(out.getvalue())))
    assert [r[0] for r in got[1:]] == ["a", "short", "b", "c", "d"]
    assert [bool(r[3]) for r in got[1:]] == [False, True, True, False, True]
    assert "no configured region" in got[3][3] and "no drivable road" in got[5][3]
    assert (stats.rows, stats.routed, stats.failed) == (5, 2, 3)


def test_custom_route_fn_is_never_replaced_by_the_shared_search(eng):
    assert batch.default_shared_fn(fake_route) is None
    assert batch.default_shared_fn(route_summary) is not None
    assert batch.default_shared_fn(batch.baseline_route) is None
    out = io.StringIO()
    stats = run_batch(io.StringIO(rows(GOOD, GOOD, GOOD)), lambda: out, fake_route, no_engine, window=10)
    assert stats.shared == 0 and stats.routed == 3
    assert list(csv.reader(io.StringIO(out.getvalue())))[1] == ["t1", "22200.0", "608.0", ""]


def test_window_is_a_hard_bound_on_buffered_rows(eng):
    pulled = []

    def source():
        for i in range(1000):
            pulled.append(i)
            yield [f"r{i}", "0.0", "0.01", "0.02", "0.01", "2026-11-18T08:15:00-05:00"]

    it = batch.iter_windowed_results(source(), H, route_summary, lambda pts: eng, BatchStats(), 7, None)
    assert pulled == []
    next(it)
    assert len(pulled) == 7  # one window, no read-ahead
    for _ in range(6):
        next(it)
    assert len(pulled) == 7
    next(it)
    assert len(pulled) == 14


def test_input_error_midstream_keeps_rows_already_buffered(tmp_path, eng):
    src, dst = tmp_path / "in.csv", tmp_path / "out.csv"
    lines = [line(f"r{i}", POINTS[0], POINTS[2 + i % 5]) for i in range(2500)]
    src.write_bytes(rows(*lines).encode() + b"\xff\xfe,1,2,3,4,5\n")
    with pytest.raises(BatchError, match="not valid UTF-8"):
        run_batch_files(str(src), str(dst), route_summary, lambda pts: eng, window=64)
    got = list(csv.reader(dst.open(newline="", encoding="utf-8")))
    assert len(got) > 1 and [r[0] for r in got[1:]] == [f"r{i}" for i in range(len(got) - 1)]


def test_stdout_is_flushed_per_window_and_at_the_end():
    class Spy(io.StringIO):
        flushes = 0

        def flush(self):
            Spy.flushes += 1
            super().flush()

    out = Spy()
    run_batch(io.StringIO(rows(*([GOOD] * 9))), lambda: out, fake_route, no_engine, window=4)
    assert 3 <= Spy.flushes <= 5
    assert out.getvalue().count("\n") == 10


@pytest.mark.parametrize("bad", [-1, 100_001, 2.5, True, "7"])
def test_invalid_window_is_refused_before_any_output(tmp_path, bad):
    src, dst = tmp_path / "in.csv", tmp_path / "out.csv"
    src.write_text(rows(GOOD))
    with pytest.raises(BatchError, match="group window"):
        run_batch_files(str(src), str(dst), fake_route, no_engine, window=bad)
    assert not dst.exists()


def test_default_mode_is_still_row_at_a_time_and_ignores_the_shared_search(eng):
    calls = []
    out = io.StringIO()
    stats = run_batch(io.StringIO(rows(*[line(f"r{i}", POINTS[0], POINTS[3 + i]) for i in range(4)])),
                      lambda: out, route_summary, lambda pts: eng,
                      shared_fn=lambda *a: calls.append(1) or [None])
    assert not calls and stats.routed == 4 and stats.shared == 0


# ---- CLI
def test_cli_group_window_flag(tmp_path, monkeypatch, capsys):
    src, dst = tmp_path / "in.csv", tmp_path / "out.csv"
    src.write_text(rows(GOOD, GOOD))
    monkeypatch.setattr(batch, "default_route_fn", lambda: fake_route)
    monkeypatch.setattr(batch, "prebuilt_engine", no_engine)
    assert cli.main(["batch", str(src), str(dst), "--group-window", "50"]) == 0
    err = capsys.readouterr().err
    assert "2 rows, 2 routed, 0 failed" in err and "shared-origin" in err
    assert len(dst.read_text().splitlines()) == 3


def test_cli_without_the_flag_is_unchanged(tmp_path, monkeypatch, capsys):
    src, dst = tmp_path / "in.csv", tmp_path / "out.csv"
    src.write_text(rows(GOOD))
    monkeypatch.setattr(batch, "default_route_fn", lambda: fake_route)
    monkeypatch.setattr(batch, "prebuilt_engine", no_engine)
    assert cli.main(["batch", str(src), str(dst)]) == 0
    assert capsys.readouterr().err.strip() == "batch: 1 rows, 1 routed, 0 failed"


@pytest.mark.parametrize("value", ["-3", "1000000", "abc"])
def test_cli_rejects_bad_window_without_creating_output(tmp_path, capsys, value):
    src, dst = tmp_path / "in.csv", tmp_path / "out.csv"
    src.write_text(rows(GOOD))
    try:
        code = cli.main(["batch", str(src), str(dst), "--group-window", value])
    except SystemExit as e:  # argparse rejects a non-integer
        code = e.code
    assert code == 2 and not dst.exists()
    assert "group window" in capsys.readouterr().err or value == "abc"
