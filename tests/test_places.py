"""Offline place/address search (#75): index build, normalization, ranking, ambiguity, missing data.

Every fixture is synthetic and written to tmp_path in the Overture column shapes; nothing
is downloaded and no real data directory is touched.
"""
from __future__ import annotations

import itertools
import json
import random

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from opennav import places
from opennav.places import (
    AmbiguousPlace,
    PlaceDataMissing,
    PlaceIndex,
    PlaceNotFound,
    build_place_index,
    normalize,
    parse_query,
)


def _bbox(lat, lon):
    return {"xmin": lon, "xmax": lon, "ymin": lat, "ymax": lat}


def write_addresses(path, rows):
    """rows: (id, number, street, unit, postcode, postal_city, lat, lon)."""
    pq.write_table(pa.Table.from_pylist([
        {"id": i, "number": n, "street": s, "unit": u, "postcode": pc, "postal_city": c,
         "address_levels": [{"value": "GA"}, {"value": c}] if c else [], "country": "US", "bbox": _bbox(la, lo)}
        for i, n, s, u, pc, c, la, lo in rows]), path)


def write_places(path, rows):
    """rows: (id, name, category, confidence, locality, postcode, lat, lon)."""
    pq.write_table(pa.Table.from_pylist([
        {"id": i, "names": {"primary": nm}, "categories": {"primary": cat}, "confidence": conf,
         "addresses": [{"freeform": None, "locality": loc, "postcode": pc, "region": "GA", "country": "US"}],
         "bbox": _bbox(la, lo)}
        for i, nm, cat, conf, loc, pc, la, lo in rows]), path)


ADDRESSES = [
    ("a1", "10", "Main St", None, "30301", "Atlanta", 33.75, -84.39),
    ("a2", "10", "Main Street East", None, "30301", "Atlanta", 33.76, -84.38),
    ("a3", "10", "Main St", None, "30060", "Marietta", 33.95, -84.55),
    ("a4", "55", "Peachtree St NE", None, "30303", "Atlanta", 33.757, -84.387),
    ("a5", "55", "Peachtree St NE", None, "30303", "Atlanta", 33.7570001, -84.3870001),  # duplicate point
    ("a6", "200", "Ponce de León Ave NE", "Apt 4", "30308", "Atlanta", 33.772, -84.366),
    ("a7", "200", "Ponce de León Ave NE", "Apt 5", "30308", "Atlanta", 33.7721, -84.3661),
    ("bad1", None, "Nowhere Rd", None, "30301", "Atlanta", 33.7, -84.4),        # no number -> skipped
    ("bad2", "5", "Main St", None, "30301", "Atlanta", float("nan"), -84.4),    # no coordinates -> skipped
]
PLACES = [
    ("p1", "Krispy Kreme", "donut_shop", 0.9, "Atlanta", "30308", 33.770, -84.380),
    ("p2", "Krispy Kreme", "donut_shop", 0.8, "Marietta", "30060", 33.950, -84.540),
    ("p3", "Ponce City Market", "shopping_center", 0.95, "Atlanta", "30308", 33.7726, -84.3656),
    ("p4", "Mary Mac's Tea Room", "restaurant", 0.9, "Atlanta", "30308", 33.7735, -84.3800),
    ("p5", "Hartsfield-Jackson Atlanta International Airport", "airport", 0.99, "Atlanta", "30320",
     33.6407, -84.4277),
    ("p6", "Piedmont Park", "park", 0.97, "Atlanta", "30309", 33.7851, -84.3738),
    ("p7", "Piedmont Hospital", "hospital", 0.9, "Atlanta", "30309", 33.8090, -84.3950),
    ("p8", "Ponce City Market", "shopping_center", 0.5, "Atlanta", "30308", 33.77262, -84.36562),  # dup POI
    ("p9", "Café Intermezzo", "cafe", 0.7, "Atlanta", "30309", 33.7930, -84.3880),
    ("p10", None, "park", 0.9, "Atlanta", "30309", 33.0, -84.0),                                  # no name
]


@pytest.fixture
def region_dir(tmp_path):
    write_addresses(tmp_path / "addresses.parquet", ADDRESSES)
    write_places(tmp_path / "places.parquet", PLACES)
    return tmp_path


@pytest.fixture
def idx(region_dir):
    out, stats = build_place_index(directory=region_dir)
    assert (stats.addresses, stats.places, stats.skipped) == (7, 9, 3)
    assert stats.sources == ("addresses.parquet", "places.parquet")
    return PlaceIndex.load(out)


# ---------------------------------------------------------------- normalization and parsing

@pytest.mark.parametrize("a,b", [
    ("Peachtree St NE", "peachtree street northeast"),
    ("Peachtree St. N.E.", "PEACHTREE STREET NORTHEAST"),
    ("Ponce de León Ave", "ponce de leon avenue"),
    ("Mary Mac's", "Mary Macs"),
    ("Tom & Jerry", "tom and jerry"),
    ("Café", "cafe"),
])
def test_normalize_equivalences(a, b):
    assert normalize(a) == normalize(b)


def test_parse_address_query_with_unit_city_zip():
    q = parse_query("200 Ponce de Leon Ave NE Apt 4, Atlanta, GA 30308-1234")
    assert (q.kind, q.number, q.unit, q.city, q.postcode) == ("address", "200", "4", "atlanta", "30308")
    assert " ".join(q.tokens) == "ponce de leon avenue northeast"


def test_parse_place_query_and_errors():
    q = parse_query("Krispy Kreme, Marietta GA")
    assert (q.kind, q.tokens, q.city) == ("place", ("krispy", "kreme"), "marietta")
    assert parse_query("10 Main St", kind="place").kind == "place"
    for bad in ("", "   ", ",,,"):
        with pytest.raises(ValueError):
            parse_query(bad)
    with pytest.raises(ValueError):
        parse_query("Piedmont Park", kind="address")


# ---------------------------------------------------------------- addresses

def test_address_exact_beats_prefix_and_zip_disambiguates(idx):
    r = idx.search("10 Main St")
    assert r.status == "ambiguous"                          # Atlanta and Marietta both exact
    assert [m.id for m in r.matches] == ["a1", "a3"]        # a2 is a prefix match, hidden by exact
    assert idx.resolve("10 Main St, Atlanta GA 30301") == (33.75, -84.39)
    assert idx.resolve("10 Main St", city="Marietta") == (33.95, -84.55)


def test_address_prefix_and_typo(idx):
    assert idx.search("55 Peachtree").best.id == "a4"       # duplicate point a5 collapses
    r = idx.search("55 Peachtre St NE")                     # typo -> fuzzy tier
    assert (r.status, r.best.id, r.best.match) == ("found", "a4", "fuzzy")


def test_address_units(idx):
    assert idx.search("200 Ponce de Leon Ave NE").status == "ambiguous"
    assert idx.resolve("200 Ponce de Leon Ave NE #5") == (33.7721, -84.3661)
    assert idx.search("200 Ponce de Leon Ave NE Apt 9").status == "not_found"


def test_address_not_found(idx):
    for q in ("11 Main St", "10 Elm St", "10 Main St, Atlanta 99999"):
        r = idx.search(q)
        assert (r.status, r.matches, r.best) == ("not_found", (), None)
        with pytest.raises(PlaceNotFound):
            idx.resolve(q)


# ---------------------------------------------------------------- places

def test_place_exact_prefix_tokens_tiers(idx):
    assert idx.search("Piedmont Park").best.match == "exact"
    r = idx.search("ponce city")
    assert (r.status, r.best.id, r.best.match) == ("found", "p3", "prefix")   # p8 duplicate collapsed
    r = idx.search("market ponce")
    assert (r.status, r.best.match) == ("found", "tokens")
    r = idx.search("atlanta airport")
    assert (r.status, r.best.category) == ("found", "airport")


def test_place_punctuation_accents_and_typos(idx):
    assert idx.search("mary macs tea room").best.id == "p4"
    assert idx.search("cafe intermezzo").best.id == "p9"
    r = idx.search("Krispy Kreem, Atlanta")
    assert (r.status, r.best.id, r.best.match) == ("found", "p1", "fuzzy")


def test_place_ambiguity_and_narrowing(idx):
    r = idx.search("Krispy Kreme")
    assert r.status == "ambiguous" and r.best is None
    assert [m.id for m in r.matches] == ["p1", "p2"]                 # higher confidence first
    with pytest.raises(AmbiguousPlace) as e:
        idx.resolve("Krispy Kreme")
    assert len(e.value.candidates) == 2
    assert idx.search("Krispy Kreme, Marietta").best.id == "p2"
    assert idx.search("Krispy Kreme", postcode="30308").best.id == "p1"
    near_marietta = (33.95, -84.55)
    r = idx.search("Krispy Kreme", near=near_marietta)
    assert r.status == "ambiguous" and r.matches[0].id == "p2"       # ranked by distance, still ambiguous
    assert idx.search("Krispy Kreme", near=near_marietta, radius_km=5).best.id == "p2"
    r = idx.search("piedmont")
    assert r.status == "ambiguous" and {m.id for m in r.matches} == {"p6", "p7"}
    assert idx.search("piedmont", category="hospital").best.id == "p7"


def test_place_not_found_and_limit(idx):
    assert idx.search("Zzyzx Diner").status == "not_found"
    assert idx.search("Krispy Kreme", limit=1).status == "ambiguous"
    assert len(idx.search("Krispy Kreme", limit=1).matches) == 1


def test_bad_arguments(idx):
    with pytest.raises(ValueError):
        idx.search("Piedmont Park", radius_km=3)
    with pytest.raises(ValueError):
        idx.search("Piedmont Park", kind="poi")


# ---------------------------------------------------------------- determinism

def test_results_independent_of_source_row_order(tmp_path):
    expected = None
    queries = ["10 Main St", "Krispy Kreme", "ponce city", "piedmont", "55 Peachtree", "Krispy Kreem"]
    rng = random.Random(75)
    for trial in range(6):
        d = tmp_path / str(trial)
        d.mkdir()
        a, p = ADDRESSES[:], PLACES[:]
        rng.shuffle(a)
        rng.shuffle(p)
        write_addresses(d / "addresses.parquet", a)
        write_places(d / "places.parquet", p)
        out, _ = build_place_index(directory=d)
        got = [PlaceIndex.load(out).search(q).to_dict() for q in queries]
        if expected is None:
            expected = got
            index_bytes = pq.read_table(out).to_pylist()
        assert got == expected
        assert pq.read_table(out).to_pylist() == index_bytes      # the index file itself is reproducible


def test_from_rows_tie_break_is_total():
    rows = [{"kind": "place", "id": f"x{i}", "label": "Twin", "name": "twin", "lat": lat, "lon": -84.0,
             "confidence": 0.5} for i, lat in enumerate((33.0, 34.0, 35.0))]
    ids = set()
    for perm in itertools.permutations(rows):
        ids.add(tuple(m.id for m in PlaceIndex.from_rows(perm).search("twin").matches))
    assert ids == {("x0", "x1", "x2")}


# ---------------------------------------------------------------- missing data

def test_build_without_sources_raises(tmp_path):
    with pytest.raises(PlaceDataMissing, match="addresses.parquet"):
        build_place_index(directory=tmp_path)


def test_load_missing_or_stale_index(tmp_path):
    with pytest.raises(PlaceDataMissing, match="build"):
        PlaceIndex.load(tmp_path / "place_index.parquet")
    pq.write_table(pa.table({"kind": ["place"]}), tmp_path / "old.parquet")
    with pytest.raises(PlaceDataMissing, match="version"):
        PlaceIndex.load(tmp_path / "old.parquet")


def test_partial_sources_report_missing_kind(tmp_path):
    write_addresses(tmp_path / "addresses.parquet", ADDRESSES)
    out, stats = build_place_index(directory=tmp_path)
    assert (stats.places, stats.sources) == (0, ("addresses.parquet",))
    idx = PlaceIndex.load(out)
    r = idx.search("Piedmont Park")
    assert r.status == "missing_data" and "places.parquet" in r.message
    assert places.main(["search", "Piedmont Park", "--index", str(out)]) == 2
    with pytest.raises(PlaceDataMissing):
        idx.resolve("Piedmont Park")
    assert idx.search("10 Main St, 30301").status == "found"


@pytest.mark.parametrize("change", ["add", "remove", "replace"])
def test_region_rejects_stale_sources(tmp_path, monkeypatch, change):
    import os
    monkeypatch.setenv("OPENNAV_DATA_DIR", str(tmp_path))
    d = tmp_path / "regions" / "atlanta"
    d.mkdir(parents=True)
    source = d / "places.parquet"
    write_places(source, PLACES)
    index, _ = build_place_index("atlanta")
    if change == "add":
        write_addresses(d / "addresses.parquet", ADDRESSES)
    elif change == "remove":
        source.unlink()
    else:
        later = index.stat().st_mtime + 10
        os.utime(source, (later, later))
    with pytest.raises(PlaceDataMissing, match="build --region atlanta"):
        PlaceIndex.for_region("atlanta")


def test_region_lookup_uses_data_dir_and_unknown_region(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENNAV_DATA_DIR", str(tmp_path))
    with pytest.raises(PlaceDataMissing):
        PlaceIndex.for_region("atlanta")
    d = tmp_path / "regions" / "atlanta"
    d.mkdir(parents=True)
    write_places(d / "places.parquet", PLACES)
    build_place_index("atlanta")
    assert PlaceIndex.for_region("atlanta").resolve("Piedmont Park") == (33.7851, -84.3738)
    with pytest.raises(ValueError, match="unknown region"):
        build_place_index("atlantis")


# ---------------------------------------------------------------- command line (offline subcommands)

def test_cli_build_and_search(region_dir, capsys):
    assert places.main(["build", "--dir", str(region_dir)]) == 0
    assert "7 addresses, 9 places, 3 rows skipped" in capsys.readouterr().out
    index = str(region_dir / "place_index.parquet")
    assert places.main(["search", "Piedmont Park", "--index", index]) == 0
    assert json.loads(capsys.readouterr().out)["matches"][0]["id"] == "p6"
    assert places.main(["search", "Krispy Kreme", "--index", index, "--near", "33.95,-84.55"]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "ambiguous"
    assert places.main(["search", "x", "--index", str(region_dir / "nope.parquet")]) == 2


def test_unsorted_rows_are_regrouped_by_house_number():
    rows = [{"kind": k, "id": f"r{i}", "name": nm, "number": num, "lat": 33.0 + i, "lon": -84.0}
            for i, (k, nm, num) in enumerate([("place", "main street cafe", ""), ("address", "main street", "10"),
                                              ("address", "elm street", "12"), ("address", "oak street", "10")])]
    for perm in itertools.permutations(rows):
        idx = PlaceIndex.from_rows(perm)
        assert idx.counts == {"address": 3, "place": 1}
        assert idx.search("10 Main St").best.id == "r1"
        assert idx.search("10 Oak").best.id == "r3"
        assert idx.search("main street cafe").best.id == "r0"


def test_benchmark_smoke(tmp_path):
    """benchmarks/place_search.py runs end to end at toy scale and its repeat pass is deterministic."""
    import subprocess
    import sys
    from pathlib import Path
    script = Path(__file__).resolve().parents[1] / "benchmarks" / "place_search.py"
    proc = subprocess.run([sys.executable, str(script), "--addresses", "500", "--places", "200", "--out",
                           str(tmp_path)], check=False, capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    assert (report["addresses"], report["places"], report["deterministic_repeat"]) == (500, 200, True)
    assert report["statuses"].get("not_found", 0) >= 2


def test_auto_falls_back_from_address_to_place_name():
    idx = PlaceIndex.from_rows([
        {"kind": "place", "id": "c1", "label": "1600 Club", "name": normalize("1600 Club"), "lat": 33.0, "lon": -84.0},
        {"kind": "address", "id": "a1", "label": "1600 Club Dr", "name": normalize("Club Dr"), "number": "1600",
         "lat": 34.0, "lon": -84.0},
    ])
    assert idx.search("1600 Club Dr").best.id == "a1"           # an address match wins
    assert idx.search("1600 Club").best.id == "a1"              # prefix "club" -> "club drive" is still an address
    r = idx.search("1600 Club", kind="place")
    assert r.best.id == "c1"
    idx2 = PlaceIndex.from_rows([{"kind": "place", "id": "c1", "label": "1600 Club", "name": "1600 club",
                                  "lat": 33.0, "lon": -84.0}])
    assert idx2.search("1600 Club").best.id == "c1"             # no addresses at all: searched as a name
    assert idx2.search("1600 Club", kind="address").status == "missing_data"
