"""Offline checks on the committed benchmark case catalog.

The catalog is allowed to grow, so nothing here pins the total number of files.
The Atlanta benchmark matrix is: 3 corridors x 2 directions x 2 departure times.
"""
import itertools
import re

import pytest

from opennav import cases
from opennav.data.regions import REGIONS

# corridor -> (forward case-id prefix, reverse case-id prefix)
CORRIDORS = {
    "capitol-ponce": ("capitol-to-ponce", "ponce-to-capitol"),
    "marietta-downtown": ("marietta-to-downtown", "downtown-to-marietta"),
    "decatur-lenox": ("decatur-to-lenox", "lenox-to-decatur"),
}
TIMES = {"0800": "wed 08:00", "1730": "wed 17:30"}
MATRIX = [
    (corridor, direction, tag)
    for corridor, tag in itertools.product(CORRIDORS, TIMES)
    for direction in (0, 1)
]


def case_id(corridor: str, direction: int, tag: str) -> str:
    return f"{CORRIDORS[corridor][direction]}-wed-{tag}"


def parse_point(text: str) -> tuple[float, float]:
    assert re.fullmatch(r"-?\d+\.\d+,-?\d+\.\d+", text), f"not a 'lat,lon' string: {text!r}"
    lat, lon = (float(x) for x in text.split(","))
    return lat, lon


def test_matrix_is_3_corridors_x_2_directions_x_2_times():
    assert len(MATRIX) == 3 * 2 * 2
    ids = [case_id(*m) for m in MATRIX]
    assert len(set(ids)) == len(ids)
    assert set(ids) <= set(cases.list_cases())


def test_pilot_case_preserved():
    assert "smyrna-to-atl" in cases.list_cases()
    assert cases.Case.load("smyrna-to-atl").observed


@pytest.mark.parametrize("corridor,direction,tag", MATRIX)
def test_benchmark_case(corridor, direction, tag):
    cid = case_id(corridor, direction, tag)
    path = cases.CASES_DIR / f"{cid}.json"
    case = cases.Case.load(cid)  # offline: just reads the JSON file

    assert case.id == cid == path.stem
    assert case.departure == TIMES[tag]
    assert case.timezone == "America/New_York"
    assert case.notes.strip()
    assert not case.observed  # no invented observed values

    o, d = parse_point(case.origin), parse_point(case.destination)
    assert o != d
    w, s, e, n = REGIONS["atlanta"]
    for lat, lon in (o, d):
        assert w <= lon <= e and s <= lat <= n
    assert case.request().departure is not None


@pytest.mark.parametrize("corridor", CORRIDORS)
def test_reverse_direction_swaps_endpoints(corridor):
    for tag in TIMES:
        fwd = cases.Case.load(case_id(corridor, 0, tag))
        rev = cases.Case.load(case_id(corridor, 1, tag))
        assert (fwd.origin, fwd.destination) == (rev.destination, rev.origin)


def test_corridors_are_distinct():
    pairs = {frozenset((c.origin, c.destination)) for c in
             (cases.Case.load(case_id(k, 0, "0800")) for k in CORRIDORS)}
    assert len(pairs) == len(CORRIDORS)


def test_all_catalog_ids_match_filenames():
    for p in cases.CASES_DIR.glob("*.json"):
        assert cases.Case.load(p.stem).id == p.stem
