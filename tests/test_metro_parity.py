"""Metro parity harness (benchmarks/metro_parity.py): comparison logic offline; engine parity on a toy network.

The Atlanta run itself is `python benchmarks/metro_parity.py` (minutes of Python baseline); not a unit test.
"""
from __future__ import annotations

import importlib.util
import json
import math
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from opennav.engine.native import MetroRouter, NativeSearch, library_path
from opennav.engine.search import Router

from test_engine import S, network
from test_summary import MORNING

BENCH = Path(__file__).resolve().parents[1] / 'benchmarks'


def _load(name):
    spec = importlib.util.spec_from_file_location(name, BENCH / f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


mp = _load('metro_parity')
requires_native = pytest.mark.skipif(not library_path().is_file(), reason='build native release cdylib first')


def _ok(distance=1000.0, duration=100.0, edges=(1, 2, 3), start=0.25, end=0.5, cost=99.0):
    return mp.Outcome(distance=distance, duration=duration, edges=list(edges), start_frac=start, end_frac=end,
                      cost=cost)


def _bad(kind='SummaryError', text='no route found between origin and destination'):
    return mp.Outcome(error=[kind, text])


def test_identical_outcomes_have_no_discrepancy():
    assert mp.compare(_ok(), _ok()) == []
    assert mp.compare(_bad(), _bad()) == []


def test_metrics_are_compared_to_the_last_bit():
    nudged = math.nextafter(1000.0, math.inf)
    (found,) = mp.compare(_ok(distance=nudged), _ok())
    assert found['kind'] == 'distance' and found['abs_diff'] == nudged - 1000.0
    (found,) = mp.compare(_ok(duration=math.nextafter(100.0, 0)), _ok())
    assert found['kind'] == 'duration'
    assert mp.same_bits(float('nan'), float('nan')) and not mp.same_bits(0.0, -0.0)
    assert mp.same_bits(None, None) and not mp.same_bits(None, 0.0)


def test_status_and_error_text_differences():
    (found,) = mp.compare(_ok(), _bad())
    assert found['kind'] == 'status' and found['native'] == 'ok'
    (found,) = mp.compare(_bad(), _ok())
    assert found['kind'] == 'status' and found['python'] == 'ok'
    (found,) = mp.compare(_bad(text='no drivable road near 1,2'), _bad())
    assert found['kind'] == 'error'
    (found,) = mp.compare(_bad(kind='RuntimeError'), _bad())
    assert found['kind'] == 'error'


def test_route_differences_are_separate_findings():
    kinds = lambda a, b: [f['kind'] for f in mp.compare(a, b)]  # noqa: E731
    assert kinds(_ok(edges=(1, 2, 4)), _ok()) == ['route_edges']
    assert kinds(_ok(start=0.26, end=0.51), _ok()) == ['route_start_frac', 'route_end_frac']
    detail, = (f for f in mp.compare(_ok(edges=(1, 9)), _ok()) if f['kind'] == 'route_edges')
    assert detail['shared_edges'] == 1 and detail['native_edges'] == 2 and detail['python_edges'] == 3


def test_cost_tolerance_ignores_rounding_but_not_real_differences():
    assert mp.compare(_ok(cost=99.0 * (1 + 1e-13)), _ok()) == []
    (found,) = mp.compare(_ok(cost=99.1), _ok())
    assert found['kind'] == 'route_cost'
    assert mp.compare(_ok(cost=99.1), _ok(), cost_rtol=0.01) == []


def test_tally_counts_every_class_of_row():
    tally = mp.Tally()
    for native, python in ((_ok(), _ok()), (_ok(cost=99.0 * (1 + 1e-13)), _ok()), (_bad(), _bad()),
                           (_ok(), _bad()), (_bad(), _ok()), (_ok(distance=1.0), _ok())):
        tally.add(native, python, mp.compare(native, python))
    assert (tally.rows, tally.both_ok, tally.both_error, tally.identical_errors) == (6, 3, 1, 1)
    assert (tally.native_ok_python_error, tally.native_error_python_ok) == (1, 1)
    assert (tally.exact_metrics, tally.identical_routes, tally.exact_cost) == (2, 3, 2)
    assert tally.discrepancy_rows == 3 and tally.by_kind == {'status': 2, 'distance': 1}
    assert 0 < tally.max_cost_rel_diff < 1e-12


def test_parse_corpus_uses_batch_validation():
    text = ('id,origin_lat,origin_lon,destination_lat,destination_lon,departure\n'
            '7,33.7,-84.4,33.8,-84.3,2026-11-18T08:15:00-05:00\n')
    ((row_id, (origin, destination, when)),) = mp.parse_corpus(text)
    assert (row_id, origin, destination) == ('7', (33.7, -84.4), (33.8, -84.3)) and when.utcoffset()
    with pytest.raises(ValueError, match='invalid'):
        mp.parse_corpus(text.replace('33.7', '133.7'))


def test_limit_threads_pins_every_blas_pool(monkeypatch):
    for name in mp.THREAD_VARIABLES:
        monkeypatch.setenv(name, '8')
    mp.limit_threads()
    assert {mp.os.environ[name] for name in mp.THREAD_VARIABLES} == {'1'}


def test_baseline_cache_round_trips_and_rejects_other_keys(tmp_path):
    path = tmp_path / 'baseline.json'
    cache = mp.BaselineCache(path, 'k')
    cache.put('1', _ok(distance=0.1 + 0.2), every=10)
    cache.put('2', _bad(), every=10)
    assert not path.exists()  # batched writes
    cache.save()
    assert not path.with_name(path.name + '.tmp').exists()
    again = mp.BaselineCache(path, 'k')
    assert again.get('1') == _ok(distance=0.1 + 0.2) and again.get('2') == _bad()
    assert mp.same_bits(again.get('1').distance, 0.1 + 0.2)  # repr round-trips doubles exactly
    assert mp.BaselineCache(path, 'other').rows == {}
    path.write_text('{not json', encoding='utf-8')
    assert mp.BaselineCache(path, 'k').rows == {}


class _FakeNative:
    """Just enough of NativeSearch for run_native: a canned search and a summary built from it."""

    def __init__(self, path=None, error=None, fallback=False):
        self.path, self.error, self.fallback = path, error, fallback
        self.fallbacks, self._peak = 0, None

    def search(self, *_):
        self.fallbacks += self.fallback
        if self.error:
            raise self.error
        return self.path

    def summary(self, *trip):
        self.search(*trip)
        return 12.5, 7.25


def test_run_native_captures_route_error_and_fallback():
    from opennav.engine.search import Path as RoutePath
    path = RoutePath([4, 5], 3.5, 0.1, 0.9)
    native = _FakeNative(path, fallback=True)
    out = mp.run_native(native, ('o', 'd', 't'))
    assert (out.distance, out.duration, out.edges, out.cost, out.fallback) == (12.5, 7.25, [4, 5], 3.5, True)
    assert 'search' not in vars(native)  # the spy is removed

    crash = mp.run_native(_FakeNative(None, error=RuntimeError('boom')), ('o', 'd', 't'))
    assert crash.error == ['RuntimeError', 'boom'] and crash.edges is None and not crash.fallback


def test_row_that_raises_does_not_stop_the_run():
    rows = [('1', ((0, 0), (1, 1), MORNING)), ('2', ((0, 0), (1, 1), MORNING))]
    natives = {'alt': _FakeNative(error=RuntimeError('boom'))}
    python = mp.Outcome(error=['RuntimeError', 'boom'])
    cache = mp.BaselineCache(None, '')
    cache.rows = {'1': python, '2': python}
    result = mp.run_parity(rows, natives, None, cache, focus={'2'})
    variant = result['variants']['alt']
    assert variant['tally']['rows'] == 2 and variant['tally']['identical_errors'] == 2
    assert variant['discrepancies'] == [] and set(result['focus']) == {'2'}
    assert variant['native_failed_ids'] == ['1', '2'] and variant['native_fallback_ids'] == []
    assert result['focus']['2']['python']['error'] == ['RuntimeError', 'boom']


@requires_native
def test_toy_network_matches_including_failures(tmp_path):
    graph = network(tmp_path)
    router = MetroRouter(graph)
    oracle = SimpleNamespace(router=Router(graph), graph=graph)
    points = [(S, S * 0.1), (S * 0.7, S), (0, S * 1.6), (S * 0.3, 2 * S), (95.0, 0.0)]  # last one: invalid latitude
    rows = [(str(index), (origin, destination, MORNING + timedelta(minutes=index)))
            for index, (origin, destination) in enumerate((o, d) for o in points for d in points)]
    natives = {name: mp.build_native(router, name) for name in mp.VARIANTS}
    result = mp.run_parity(rows, natives, oracle, focus={'0'})
    for name, variant in result['variants'].items():
        tally = variant['tally']
        assert variant['discrepancies'] == [], name
        assert tally['rows'] == 25 and tally['both_error'] >= 9 and tally['both_ok'] >= 9
        assert tally['identical_errors'] == tally['both_error'] and tally['exact_cost'] == tally['both_ok']
    assert result['focus']['0']['alt']['distance'] == result['focus']['0']['python']['distance']


@requires_native
def test_a_wrong_native_answer_is_reported(tmp_path, monkeypatch):
    graph = network(tmp_path)
    router = MetroRouter(graph)
    oracle = SimpleNamespace(router=Router(graph), graph=graph)
    native = NativeSearch(router)
    real = native.summary
    monkeypatch.setattr(native, 'summary', lambda *trip: tuple(math.nextafter(x, math.inf) for x in real(*trip)))
    rows = [('a', ((S, S * 0.1), (S * 0.7, S), MORNING))]
    result = mp.run_parity(rows, {'alt': native}, oracle)
    (row,) = result['variants']['alt']['discrepancies']
    assert [f['kind'] for f in row['differences']] == ['distance', 'duration']
    assert result['variants']['alt']['tally']['exact_metrics'] == 0
    json.dumps(result)  # the report is serializable


def test_report_cli_exit_codes(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(mp, 'limit_threads', lambda: None)
    missing = tmp_path / 'no_such_library.dll'
    assert mp.main(['--rows', '1', '--library', str(missing)]) == 2
    assert 'cannot run' in capsys.readouterr().err
    with pytest.raises(SystemExit):
        mp.main(['--rows', '0'])
