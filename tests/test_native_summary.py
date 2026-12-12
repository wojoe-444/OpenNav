"""Offline parity for the optional release library. See native/README.md for build commands."""
from datetime import timedelta
from types import SimpleNamespace

import numpy as np
import pytest

from opennav.engine.native import MetroRouter, NativeSearch, library_path
from opennav.engine.profile import CostModel, Params
from opennav.engine.search import Router, Snap
from opennav.engine.summary import route_summary, SummaryError
from test_engine import network, _edge, S
from test_summary import MORNING, SUNDAY, loop, traffic


requires_native = pytest.mark.skipif(not library_path().is_file(), reason='build native release cdylib first')


def _snap(*edges):
    return Snap(0, 0, 0, list(edges))


def test_compact_index_has_same_points_owners_and_snap_order(tmp_path):
    graph = network(tmp_path)
    compact = MetroRouter(graph)
    standard = Router(graph)
    np.testing.assert_array_equal(compact._tree.data, standard._tree.data)
    np.testing.assert_array_equal(compact._snap_owner, standard._snap_owner)
    for point in graph.geom:
        assert compact.snap(*point) == standard.snap(*point)


@requires_native
@pytest.mark.parametrize('lazy', [True, False])
def test_directed_turns_penalties_time_and_partial_edges(tmp_path, lazy):
    graph = network(tmp_path)
    graph.banned.add((_edge(graph, 'AB'), _edge(graph, 'BC')))
    router = MetroRouter(graph, CostModel(graph, Params(restricted_penalty_s=300)))
    oracle = SimpleNamespace(graph=graph, router=Router(graph, router.model))
    native = NativeSearch(router, lazy_traffic=lazy)
    points = [(S, S * 0.1), (S * 0.7, S), (0, S * 1.6), (S * 0.3, 2 * S)]
    for when in (MORNING, SUNDAY, MORNING + timedelta(minutes=1), MORNING):
        for origin in points:
            for destination in points:
                assert native.summary(origin, destination, when) == route_summary(oracle, origin, destination, when)
                src, dst = router.snap(*origin), router.snap(*destination)
                expected, = oracle.router.search(src, dst, when, alternatives=0)
                assert native.search(src, dst, when) == expected
    assert native.reweights == (0 if lazy else 4)
    with pytest.raises(SummaryError, match='explicit UTC offset'):
        native.summary(points[0], points[1], MORNING.replace(tzinfo=None))
    with pytest.raises(SummaryError, match='finite'):
        native.summary((np.nan, 0), points[1], MORNING)


@requires_native
def test_return_to_start_edge_and_unreachable(loop, traffic):
    native = NativeSearch(loop.router)
    origin, destination = (0, 0.8 * S), (0, 0.3 * S)
    assert native.summary(origin, destination, MORNING) == route_summary(loop, origin, destination, MORNING)
    assert native.summary(destination, origin, MORNING) == route_summary(loop, destination, origin, MORNING)
    loop.router.turn_route = np.full_like(loop.router.turn_route, np.inf)
    for route in (native.summary, lambda *trip: route_summary(loop, *trip)):
        with pytest.raises(SummaryError, match='no route found'):
            route(origin, destination, SUNDAY)
    assert native._bounds is None


@requires_native
def test_exact_tie_uses_oracle_and_cheap_weights_disable_bounds(tmp_path, monkeypatch):
    graph = network(tmp_path)
    router = Router(graph)
    native = NativeSearch(router)
    monkeypatch.setattr(router.model, 'edge_times', lambda *args, **kwargs: np.ones(graph.n_edges) * 0.01)
    snap = _snap((0, 0.5), (1, 0.5))
    assert native.search(snap, snap, MORNING) == router.search(snap, snap, MORNING, alternatives=0)[0]
    assert native.fallbacks == 1
    assert native._bounds is None


@requires_native
def test_dijkstra_fractions_and_min_arc(tmp_path):
    graph = network(tmp_path)
    router = Router(graph)
    native = NativeSearch(router, landmarks=False)
    fractions = (0.0, 0.5, 1.0, float(np.nextafter(1.0, np.inf)))
    for start in fractions:
        for end in fractions:
            src, dst = _snap((0, start)), _snap((0, end))
            expected, = router.search(src, dst, None, traffic=False, alternatives=0)
            assert native.search(src, dst, None, traffic=False) == expected


@requires_native
def test_endpoint_roundoff_on_unused_direction(tmp_path):
    router = MetroRouter(network(tmp_path))
    native = NativeSearch(router, lazy_traffic=True)
    endpoint = _snap((0, 1.0000000000000002), (1, 0.0))
    target = _snap((1, 0.5))
    expected, = router.search(endpoint, target, MORNING, alternatives=0)
    assert expected.edges == [1]
    assert native.search(endpoint, target, MORNING) == expected


@requires_native
def test_invalid_snaps_rejected_on_either_end(tmp_path):
    router = MetroRouter(network(tmp_path))
    native = NativeSearch(router)
    target = _snap((1, 0.5))
    invalid_snaps = [_snap(), _snap((-1, 0.5)), _snap((router.g.n_edges, 0.5))]
    invalid_snaps.extend(_snap((0, frac), (1, 0.0)) for frac in (-1e-12, 1 + 1e-12, np.nan, np.inf, -np.inf))
    for invalid in invalid_snaps:
        for src, dst in ((invalid, target), (target, invalid)):
            with pytest.raises(ValueError, match='invalid native snap'):
                native.search(src, dst, MORNING)
