"""Congestion alerts count contiguous, traveled meters (synthetic inputs only)."""
from types import SimpleNamespace

import numpy as np

from opennav.providers.opennav_local import _congestion

SLOW, JAM, FREE = 1.5, 2.0, 1.0


def cong(factors, lengths, roads, edges=None):
    """factors/lengths/roads are per traversal; edge ids default to distinct edges."""
    edges = list(range(len(factors))) if edges is None else edges
    f = np.ones(max(edges) + 1)
    for e, v in zip(edges, factors):
        f[e] = v
    runs, prev = [], object()
    for r in roads:
        if runs and r == prev:
            runs[-1].edges.append(0)
        else:
            runs.append(SimpleNamespace(label=r, edges=[0]))
        prev = r
    return _congestion(edges, np.array(lengths, float), f, runs)


def test_adjacent_slow_stretches_merge_over_threshold():
    out = cong([SLOW, SLOW], [250, 250], ["I-75 S"] * 2)
    assert [(c.road, c.level, c.distance_m) for c in out] == [("I-75 S", "SLOW", 500)]


def test_free_flow_gap_splits_stretches():
    # Same pair separated by a normal edge: each 250 m is below the minimum.
    assert cong([SLOW, FREE, SLOW], [250, 800, 250], ["I-75 S"] * 3) == []
    # Long enough stretches on both sides stay separate alerts.
    out = cong([SLOW, FREE, SLOW], [500, 800, 450], ["I-75 S"] * 3)
    assert [c.distance_m for c in out] == [500, 450]


def test_severity_change_does_not_merge():
    out = cong([SLOW, JAM], [450, 450], ["I-75 S"] * 2)
    assert [(c.level, c.distance_m) for c in out] == [("SLOW", 450), ("TRAFFIC_JAM", 450)]
    assert cong([SLOW, JAM], [250, 250], ["I-75 S"] * 2) == []


def test_road_change_does_not_merge():
    out = cong([SLOW, SLOW], [450, 450], ["I-75 S", "I-85 S"])
    assert [(c.road, c.distance_m) for c in out] == [("I-75 S", 450), ("I-85 S", 450)]


def test_short_trip_on_long_slow_edge_is_not_an_alert():
    # 1 km slow edge, but only 100 m driven (clipped first/last edge).
    assert cong([SLOW], [100], ["Peachtree St"]) == []
    # Full traversal still alerts with its full length.
    assert [c.distance_m for c in cong([SLOW], [1000], ["Peachtree St"])] == [1000]


def test_repeated_edge_counts_each_traversal_and_position_road():
    # Edge 0 is slow and driven twice (loop); the second pass is on another road name.
    out = cong([SLOW, SLOW, SLOW], [300, 300, 300], ["A", "A", "B"], edges=[0, 1, 0])
    assert [(c.road, c.distance_m) for c in out] == [("A", 600)]
    out = cong([SLOW, SLOW], [500, 500], ["A", "B"], edges=[0, 0])
    assert [(c.road, c.distance_m) for c in out] == [("A", 500), ("B", 500)]


def test_exactly_400m_kept_and_zero_length_ignored():
    out = cong([SLOW, FREE, SLOW, SLOW], [400, 0, 200, 200], ["A"] * 4)
    # the zero-length traversal neither breaks nor extends a stretch: 400 + 400 merge to 800
    assert [c.distance_m for c in out] == [800]
