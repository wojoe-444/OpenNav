"""OvertureGeocoder.geocode ambiguity handling, using a stubbed address table (no data files)."""
import itertools

import pytest

from opennav.geocode import OvertureGeocoder, _norm


def _index(rows):
    """rows: (number, street, postcode, lat, lon) -> the index shape built by _table()."""
    idx: dict = {}
    for num, st, pc, lat, lon in rows:
        idx.setdefault((num, _norm(st)), []).append((lat, lon, pc))
    return idx


def _geocoder(monkeypatch, regions: dict[str, list]):
    """Geocoder over stub regions; `regions` maps name -> rows (name order = region order)."""
    tables = {name: _index(rows) for name, rows in regions.items()}
    monkeypatch.setattr(OvertureGeocoder, "_table", lambda self, region: tables.get(region))
    return OvertureGeocoder(list(regions))


def test_exact_beats_prefix(monkeypatch):
    g = _geocoder(monkeypatch, {"a": [
        ("10", "Main Street East", "30301", 1.0, 1.0),
        ("10", "Main St", "30301", 2.0, 2.0),
    ]})
    assert g.geocode("10 Main St, Atlanta 30301") == (2.0, 2.0)


def test_exact_in_later_region_beats_prefix_in_earlier_region(monkeypatch):
    g = _geocoder(monkeypatch, {
        "a": [("10", "Main Street East", "30301", 1.0, 1.0)],
        "b": [("10", "Main Street", "30301", 2.0, 2.0)],
    })
    assert g.geocode("10 Main St") == (2.0, 2.0)


def test_single_prefix_match_is_returned(monkeypatch):
    g = _geocoder(monkeypatch, {"a": [("10", "Peachtree Street NE", "30301", 3.0, 4.0)]})
    assert g.geocode("10 Peachtree") == (3.0, 4.0)


def test_distinct_prefix_matches_are_ambiguous_not_averaged(monkeypatch):
    g = _geocoder(monkeypatch, {"a": [
        ("10", "Peachtree Street", "30301", 1.0, 1.0),
        ("10", "Peachtree Road", "30301", 3.0, 3.0),
    ]})
    assert g.geocode("10 Peachtree") is None


def test_distinct_exact_candidates_are_ambiguous(monkeypatch):
    g = _geocoder(monkeypatch, {"a": [
        ("10", "Main St", "30301", 1.0, 1.0),
        ("10", "Main St", "30302", 1.0, 2.0),
    ]})
    assert g.geocode("10 Main St") is None


def test_duplicate_coordinates_are_deduplicated(monkeypatch):
    g = _geocoder(monkeypatch, {
        "a": [("10", "Main St", "30301", 1.0, 2.0), ("10", "Main Street", "30301", 1.0, 2.0)],
        "b": [("10", "Main St", "30301", 1.0, 2.0 + 1e-9)],  # float noise from an overlapping region
    })
    assert g.geocode("10 Main St") == (1.0, 2.0)


def test_zip_filter_applies_before_ranking(monkeypatch):
    g = _geocoder(monkeypatch, {"a": [
        ("10", "Main St", "30302", 1.0, 1.0),                 # exact name, wrong ZIP
        ("10", "Main Street East", "30301", 2.0, 2.0),        # prefix name, requested ZIP
    ]})
    assert g.geocode("10 Main St, Atlanta GA 30301") == (2.0, 2.0)


def test_zip_filter_resolves_otherwise_ambiguous_hits(monkeypatch):
    g = _geocoder(monkeypatch, {"a": [
        ("10", "Main St", "30301", 1.0, 1.0),
        ("10", "Main St", "30302", 5.0, 5.0),
    ]})
    assert g.geocode("10 Main St, Atlanta 30302") == (5.0, 5.0)


def test_zip_with_no_match_returns_none(monkeypatch):
    g = _geocoder(monkeypatch, {"a": [("10", "Main St", "30301", 1.0, 1.0)]})
    assert g.geocode("10 Main St, Atlanta 99999") is None


def test_wrong_number_and_unparsable_return_none(monkeypatch):
    g = _geocoder(monkeypatch, {"a": [("10", "Main St", "30301", 1.0, 1.0)]})
    assert g.geocode("11 Main St") is None
    assert g.geocode("Main St") is None


def test_missing_regions_are_skipped(monkeypatch):
    g = _geocoder(monkeypatch, {"empty": [], "a": [("10", "Main St", "30301", 1.0, 1.0)]})
    assert g.geocode("10 Main St") == (1.0, 1.0)


ROWS_A = [
    ("10", "Main St", "30301", 1.0, 1.0),
    ("10", "Main Street East", "30301", 2.0, 2.0),
    ("10", "Main St", "30301", 1.0, 1.0),  # duplicate
]
ROWS_B = [
    ("10", "Main St", "30399", 9.0, 9.0),  # cross-ZIP
    ("10", "Main Street West", "30301", 3.0, 3.0),
]


@pytest.mark.parametrize("query,expected", [
    ("10 Main St", None),                    # exact (1,1) and cross-ZIP exact (9,9) -> ambiguous
    ("10 Main St, Atlanta 30301", (1.0, 1.0)),
    ("10 Main St, Atlanta 30399", (9.0, 9.0)),
    ("10 Main", None),                       # distinct prefix hits
    ("10 Main, Atlanta 30301", None),
])
def test_result_independent_of_insertion_and_region_order(monkeypatch, query, expected):
    results = set()
    for rows_a, rows_b, order in itertools.product(
        (ROWS_A, ROWS_A[::-1]), (ROWS_B, ROWS_B[::-1]), (("a", "b"), ("b", "a"))
    ):
        regions = {"a": rows_a, "b": rows_b}
        g = _geocoder(monkeypatch, {k: regions[k] for k in order})
        results.add(g.geocode(query))
    assert results == {expected}
